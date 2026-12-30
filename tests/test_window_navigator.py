"""WindowNavigatorPanel 从 main_window 拆出后的回归测试。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_window_navigator.py -v

守卫两件易碎的事：
1. main_window ↔ window_navigator 的循环 import 能正常加载（延迟引用打破环）。
2. 导航面板对 MainWindow 的延迟引用路径（isinstance 过滤 / 静态方法）可用。
一旦有人把延迟引用改回顶层 import 或改了符号名，这些会先失败。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _use_windows_ui_font(test, widget):
    """Give Windows offscreen the same glyph metrics as the desktop."""
    if sys.platform == 'win32' and test.app.platformName() == 'offscreen':
        from PyQt6.QtGui import QFontDatabase
        font_id = QFontDatabase.addApplicationFont(os.path.join(os.environ['WINDIR'], 'Fonts', 'segoeui.ttf'))
        test.assertGreaterEqual(font_id, 0)
        test.addCleanup(QFontDatabase.removeApplicationFont, font_id)
        font = widget.font()
        font.setFamily(QFontDatabase.applicationFontFamilies(font_id)[0])
        widget.setFont(font)


class TestWindowNavigatorExtraction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_both_modules_import(self):
        import main_window
        import window_navigator
        # 类确实住在新模块里，main_window 只是再导出
        self.assertIs(main_window.WindowNavigatorPanel,
                      window_navigator.WindowNavigatorPanel)
        self.assertEqual(window_navigator.WindowNavigatorPanel.__module__,
                         'window_navigator')

    def test_floating_title_moves_only_its_panel(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtGui import QWindow
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        from window_navigator import WindowNavigatorPanel

        for backend, accepted, auto_hide in [
                ('wayland', True, True), ('wayland', False, True),
                ('xcb', True, False), ('xcb', False, False), ('xcb', True, True)]:
            with self.subTest(backend=backend, accepted=accepted, auto_hide=auto_hide), patch(
                    'window_navigator.QApplication.platformName', return_value=backend), patch.object(
                    QApplication, 'applicationState', return_value=Qt.ApplicationState.ApplicationActive):
                panel = WindowNavigatorPanel()
                self.addCleanup(panel.deleteLater)
                panel._edge_tab.auto_hide = auto_hide
                panel.move(150, 100)
                panel.show()
                self.app.processEvents()
                label = panel.title_label
                grip = panel.group_move_grip
                # Press in the blank part of the header, close to the separate group handle.
                pos = QPoint(label.width() - 4, label.height() // 2)
                self.assertIs(panel.childAt(label.mapTo(panel, pos)), label)
                self.assertIs(panel.childAt(grip.geometry().center()), grip)
                origin = panel.pos()
                delta = QPoint(36, 24)
                with patch.object(QWindow, 'startSystemMove', return_value=accepted) as move:
                    QTest.mouseClick(label, Qt.MouseButton.RightButton, pos=pos)
                    move.assert_not_called()
                    QTest.mousePress(label, Qt.MouseButton.LeftButton, pos=pos)
                    if backend == 'xcb' and auto_hide:
                        move.assert_not_called()
                    else:
                        move.assert_called_once()
                    QTest.mouseMove(label, pos + delta)
                    QTest.mouseRelease(label, Qt.MouseButton.LeftButton, pos=pos)
                moves_locally = backend == 'xcb' and (auto_hide or not accepted)
                self.assertEqual(panel.pos(), origin + delta if moves_locally else origin)
                panel.hide()

    def test_x11_focus_grab_keeps_panel_visible_until_focus_settles(self):
        import ctypes
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        active = Qt.ApplicationState.ApplicationActive
        inactive = Qt.ApplicationState.ApplicationInactive
        with patch('window_navigator.QApplication.platformName', return_value='xcb'), patch(
                'window_navigator.QApplication.applicationState', return_value=active) as state:
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            self.app.processEvents()  # Settle the initial activation before simulating focus loss.
            event = (ctypes.c_ubyte * 32)()
            event[0], event[8] = 10, 1  # FocusOut, NotifyGrab
            panel._x11_focus.nativeEventFilter(b'xcb_generic_event_t', ctypes.addressof(event))
            state.return_value = inactive
            panel._sync_floating_visibility(inactive)
            self.assertTrue(panel.isVisible())
            area = panel.screen().availableGeometry()
            panel.move(area.topLeft())
            with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()):
                panel._edge_tab.check_pointer()
            self.assertTrue(panel.isVisible())
            self.assertIsNone(panel._edge_tab.docked_edge)
            event[8] = 0  # Real focus transfer while the window manager owns the grab.
            panel._x11_focus.nativeEventFilter(b'xcb_generic_event_t', ctypes.addressof(event))
            self.app.processEvents()
            self.assertFalse(panel.isVisible())
            state.return_value = active
            panel._sync_floating_visibility(active)
            self.assertTrue(panel.isVisible())
            panel.hide()

    def test_embedded_clip_change_queues_hover_check_without_viewport_resize(self):
        from unittest.mock import patch
        from PyQt6.QtWidgets import QWidget
        from window_navigator import WindowNavigatorPanel

        host = QWidget()
        panel = WindowNavigatorPanel(host, embedded=True)
        panel.set_folded(False)
        panel.setFixedSize(600, 400)
        host.resize(200, 400)
        host.show()
        try:
            self.app.processEvents()
            viewport = panel.window_list.viewport()
            original_size = viewport.size()
            narrow = viewport.visibleRegion().boundingRect().width()
            with patch.object(panel, '_queue_hover_refresh') as refresh:
                for width in (600, 200):
                    host.resize(width, 400)
                    self.app.processEvents()
                    viewport.repaint()
                    self.assertEqual(viewport.size(), original_size)
                    self.assertEqual(panel._hover_visible_rect, viewport.visibleRegion().boundingRect())
                    self.assertEqual(panel._hover_visible_rect.width() > narrow, width == 600)
                    refresh.assert_called()
                    refresh.reset_mock()
        finally:
            host.close()
            host.deleteLater()

    def test_fold_embedded_list_releases_sidebar_height(self):
        from unittest.mock import patch
        from window_navigator import WindowNavigatorPanel
        panel = WindowNavigatorPanel(embedded=True)
        self.addCleanup(panel.deleteLater)
        panel.show()
        with patch('app_config.update_config'):
            panel.fold_button.setChecked(False)
            expanded = panel.sizeHint().height()
            panel.fold_button.click()
            self.app.processEvents()
            self.assertTrue(panel.navigator_body.isHidden())
            self.assertTrue(panel.window_menu_button.isVisible())
            self.assertLess(panel.sizeHint().height(), expanded)
            panel.fold_button.click()
            self.assertTrue(panel.window_list.isVisible())

    def test_folded_header_labels_fit_the_sidebar(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from i18n import get_language, set_language, SUPPORTED_LANGUAGES, t
        from window_navigator import WindowNavigatorPanel

        self.addCleanup(set_language, get_language())
        panel = WindowNavigatorPanel(embedded=True)
        _use_windows_ui_font(self, panel)
        self.addCleanup(panel.deleteLater)
        with patch('app_config.update_config'):
            panel.fold_button.setChecked(True)
        panel.show()
        for language in SUPPORTED_LANGUAGES:
            set_language(language)
            panel.apply_language()
            for width, scale in ((296, 14 / 12), (200, 2), (640, 1)):
                with self.subTest(language=language, width=width, scale=scale):
                    panel.apply_gui_font_scale(scale)
                    panel.setFixedWidth(width)
                    self.app.processEvents()
                    for button, key in ((panel.fold_button, "window.show_window_list"),
                                        (panel.window_menu_button, "window.switch_window")):
                        self.assertEqual(button.accessibleName(), t(key))
                        self.assertEqual(button.toolTip(), t(key) if button is panel.fold_button else '')
                        self.assertEqual(button.visibleRegion().boundingRect(), button.rect())
                        self.assertGreaterEqual(button.width(), button.sizeHint().width())
                        if width >= 296:
                            self.assertNotEqual(button.toolButtonStyle(), Qt.ToolButtonStyle.ToolButtonIconOnly)
                        if width == 640:
                            self.assertEqual(button.text(), t(key))
                    self.assertLess(panel.fold_button.geometry().right(), panel.window_menu_button.x())
                    self.assertLess(panel.window_menu_button.geometry().right(), panel.group_move_grip.x())

        panel.maximize_all_btn.show()
        panel.setFixedWidth(200)
        panel.apply_gui_font_scale(2)
        self.app.processEvents()
        maximize = panel.maximize_all_btn
        self.assertEqual(maximize.visibleRegion().boundingRect(), maximize.rect())
        self.assertLess(panel.window_menu_button.geometry().right(), maximize.x())
        self.assertLess(maximize.geometry().right(), panel.group_move_grip.x())

    def test_navigator_options_fit_across_sidebar_sizes(self):
        from PyQt6.QtCore import QPoint
        from PyQt6.QtWidgets import QCheckBox
        from i18n import get_language, set_language, SUPPORTED_LANGUAGES, t
        from window_navigator import WindowNavigatorPanel

        self.addCleanup(set_language, get_language())
        panel = WindowNavigatorPanel(embedded=True)
        _use_windows_ui_font(self, panel)
        panel.set_folded(False)
        self.addCleanup(panel.deleteLater)
        panel.window_list.show_drag_hint(True)
        panel.show()
        panel.maximize_all_btn.show()
        height = panel.full_height_checkbox
        self.assertCountEqual(panel.findChildren(QCheckBox), [panel.embed_checkbox, height])
        controls = (panel.embed_checkbox, height, panel.settings_btn)
        for language in SUPPORTED_LANGUAGES:
            set_language(language)
            panel.apply_language()
            for scale in (1, 1.5, 2):
                panel.apply_gui_font_scale(scale)
                for width in (800, 320, 200, 800):
                    with self.subTest(language=language, scale=scale, width=width):
                        panel.resize(width, 420)
                        self.app.processEvents()
                        for box in controls:
                            self.assertEqual(box.visibleRegion().boundingRect(), box.rect())
                            self.assertGreater(box.y(), panel.window_list.geometry().bottom())
                            self.assertLessEqual(abs(box.geometry().center().y()
                                                     - controls[0].geometry().center().y()), 1)
                        self.assertLess(panel.embed_checkbox.geometry().right(), height.x())
                        self.assertLess(height.geometry().right(), panel.settings_btn.x())
                        maximize = panel.maximize_all_btn
                        self.assertEqual(maximize.visibleRegion().boundingRect(), maximize.rect())
                        self.assertLess(panel.fold_button.geometry().right(), maximize.x())
                        self.assertLess(maximize.geometry().right(), panel.group_move_grip.x())
                        self.assertLess(maximize.geometry().bottom(), panel.search_input.mapTo(panel, QPoint()).y())
                        self.assertEqual(panel.maximize_all_btn.accessibleName(), t("window.maximize_all"))
                        listing = panel.window_list
                        hint = listing.drag_hint_label
                        self.assertEqual(hint.y(), listing.viewport().geometry().bottom() + 1)
                        self.assertTrue(listing.rect().contains(hint.geometry()))
                        self.assertLessEqual(hint.fontMetrics().horizontalAdvance(hint.text()), hint.width())
                        self.assertEqual(hint.toolTip(), t("window.drag_hint"))
                        self.assertEqual(hint.accessibleName(), t("window.drag_hint"))
                        self.assertEqual(height.accessibleName(), t("sidebar.full_height"))
                        self.assertGreaterEqual(height.width(), height.sizeHint().width())
                        box = panel.embed_checkbox
                        self.assertGreaterEqual(box.width(), box.sizeHint().width())
                        self.assertTrue(box.text() or not box.icon().isNull())
                        self.assertTrue(panel.embed_checkbox.isChecked())
                        self.assertEqual(panel.embed_checkbox.accessibleName(), t("window.embed_checkbox"))
                        if width == 800:
                            self.assertEqual(panel.embed_checkbox.text(), t("window.embed_checkbox"))
                            self.assertEqual(hint.text(), t("window.drag_hint"))

    def test_short_embedded_panel_preserves_requested_list_height(self):
        from window_navigator import WindowNavigatorPanel

        panel = WindowNavigatorPanel(embedded=True)
        panel.set_folded(False)
        self.addCleanup(panel.deleteLater)
        panel.apply_gui_font_scale(32 / 12)
        panel.set_embedded_list_height(240)
        panel.window_list.show_drag_hint(True)
        panel.show()
        for height in (600, 320, 600):
            panel.resize(220, height)
            self.app.processEvents()
            self.assertEqual(panel.embedded_list_height(), 240)
            self.assertEqual(panel.window_list.height() == 240, height == 600)
            self.assertLess(panel.window_list.geometry().bottom(), panel.embed_checkbox.y())
            listing = panel.window_list
            hint = listing.drag_hint_label
            self.assertEqual(hint.y(), listing.viewport().geometry().bottom() + 1)
            self.assertEqual(hint.height(), hint.sizeHint().height())
        listing.addItems([str(i) for i in range(50)])
        listing.scrollToBottom()
        self.app.processEvents()
        self.assertTrue(listing.viewport().rect().contains(listing.visualItemRect(listing.item(49)).center()))
        self.assertEqual(hint.y(), listing.viewport().geometry().bottom() + 1)
        listing.show_drag_hint(False)
        self.app.processEvents()
        self.assertTrue(hint.isHidden())
        self.assertEqual(listing.viewportMargins().bottom(), 0)

    def test_navigator_scrollbars_follow_overflow(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.update_config'), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            for embedded in (False, True):
                panel = WindowNavigatorPanel(embedded=embedded)
                self.addCleanup(panel.deleteLater)
                if embedded:
                    # A previous window may have saved a folded sidebar.
                    panel.set_folded(False)
                view = panel.window_list
                view.setFixedSize(220, 150)
                panel.show()
                view.show()
                self.app.processEvents()
                view.clear()
                view.addItem('Map')
                view.doItemsLayout()
                self.app.processEvents()
                horizontal, vertical = view.horizontalScrollBar(), view.verticalScrollBar()
                self.assertEqual((horizontal.maximum(), vertical.maximum()), (0, 0))
                self.assertEqual(view.textElideMode(), Qt.TextElideMode.ElideNone)
                view.addItems(['Garden' * 20] * 15)
                view.doItemsLayout()
                self.app.processEvents()
                self.assertTrue(horizontal.isVisible() and vertical.isVisible())
                self.assertGreater(horizontal.maximum(), 0)
                self.assertGreater(vertical.maximum(), 0)
                self.assertEqual(horizontal.sizeHint().height(), 10)
                self.assertEqual(vertical.sizeHint().width(), 10)
                horizontal.setValue(horizontal.maximum())
                self.assertLessEqual(view.visualItemRect(view.item(1)).right(), view.viewport().rect().right())
                for i in range(1, view.count()):
                    view.item(i).setHidden(True)
                view.doItemsLayout()
                self.app.processEvents()
                self.assertEqual((horizontal.maximum(), vertical.maximum()), (0, 0))
                panel.close()

    def test_name_tip_keycap_and_path(self):
        from types import SimpleNamespace
        from PyQt6.QtGui import QShortcut, QKeySequence
        from PyQt6.QtWidgets import QListWidgetItem
        from window_navigator import WindowNavigatorPanel, _NavigatorNameTip, _NAV_TIP_ROLE, _FALLBACK_THEME

        tip = _NavigatorNameTip(None)
        _use_windows_ui_font(self, tip)
        tip.apply_theme(_FALLBACK_THEME)
        shortcut = QShortcut("Ctrl+1", tip)
        panel = SimpleNamespace(_number_shortcuts={1: shortcut})
        item = QListWidgetItem()
        for keys in ("Ctrl+1", "Alt+1"):
            shortcut.setKey(keys)
            native = shortcut.key().toString(QKeySequence.SequenceFormat.NativeText)
            for folder in ("/A&B/<map>", "/atlas/" + "地图/" * 80 + "index", None):
                WindowNavigatorPanel._set_row_label(panel, item, 1, "Atlas", folder)
                tip.fit_content(*item.data(_NAV_TIP_ROLE), 280)
                self.assertEqual(tip.keycap.text(), native)
                self.assertFalse(tip.keycap.isHidden())
                self.assertTrue(tip.rect().contains(tip.keycap.geometry()))
                self.assertLess(tip.keycap.geometry().right(), tip.contentsRect().left())
                self.assertLessEqual(tip.width(), 280)
                if folder and len(folder) > 80:
                    self.assertIn("…", tip.text())
                    self.assertTrue(tip.text().endswith("index"))
                    self.assertIn(folder, item.toolTip())
                else:
                    self.assertEqual(tip.text(), folder or "")
        shortcut.setEnabled(False)
        WindowNavigatorPanel._set_row_label(panel, item, 1, "Atlas", "/atlas")
        tip.fit_content(*item.data(_NAV_TIP_ROLE), 280)
        self.assertTrue(tip.keycap.isHidden())
        self.assertEqual(tip.contentsMargins().left(), 12)
        self.assertEqual(tip.text(), "/atlas")

    def test_name_tip_placement_at_screen_edges(self):
        from PyQt6.QtCore import QRect, QSize
        from window_navigator import NoHighlightDelegate

        screen = QRect(-900, 30, 900, 700)
        size = QSize(270, 26)
        for listing in (QRect(-900, 140, 220, 430), QRect(-225, 140, 220, 430),
                        QRect(-800, 140, 700, 430), QRect(-800, 30, 700, 480),
                        QRect(screen)):
            row = QRect(listing.x(), listing.y() + 50, listing.width(), 42)
            pos = NoHighlightDelegate._tooltip_position(listing, row, size, screen)
            tip = QRect(pos, size)
            self.assertTrue(screen.contains(tip))
            self.assertTrue(row.contains(tip) if listing == screen else not listing.intersects(tip))
        self.assertIsNone(NoHighlightDelegate._tooltip_position(
            screen, row, QSize(270, row.height() + 1), screen))
        listing = QRect(-800, 140, 220, 430)
        for size in (QSize(270, screen.height() + 1), QSize(screen.width() + 1, 26)):
            self.assertIsNone(NoHighlightDelegate._tooltip_position(listing, row, size, screen))

    def test_navigator_lists_visible_main_windows(self):
        import main_window
        from window_navigator import WindowNavigatorPanel
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QApplication
        active = patch.object(QApplication, 'applicationState', return_value=Qt.ApplicationState.ApplicationActive)
        active.start()
        self.addCleanup(active.stop)
        windows = []
        try:
            for title in ('NAV_T1', 'NAV_T2'):
                w = main_window.MainWindow()
                w._window_cwd = os.path.join(os.getcwd(), "sample-project-with-a-long-name", title + "-workspace")
                w.setWindowTitle(title)
                w.show()
                windows.append(w)
            self.app.processEvents()

            nav = WindowNavigatorPanel()
            nav._refresh_window_list()  # 走 isinstance(w, main_window.MainWindow)
            from PyQt6.QtCore import QEvent, Qt
            from PyQt6.QtCore import QPoint, QPointF
            from PyQt6.QtGui import QHelpEvent, QMouseEvent
            # A wide child view can still be clipped by its floating parent.
            nav._edge_tab.auto_hide = False
            nav.move(20, 20)
            nav.resize(650, 330)
            nav.show()
            view = nav.window_list
            item = next(view.item(i) for i in range(view.count())
                        if view.item(i).data(Qt.ItemDataRole.UserRole) == id(windows[0]))
            self.assertTrue(view.isVisible())
            item.setText("1. stellar_smart_terminal")
            view.item(1 if view.row(item) == 0 else 0).setText("very long row " * 40)
            for width, scroll, clipped in ((95, 0, True), (600, 0, False), (600, 50, True)):
                view.setFixedWidth(width)
                self.app.processEvents()
                view.scrollToItem(item)
                view.horizontalScrollBar().setValue(scroll)
                pt = view.visualItemRect(item).intersected(view.viewport().rect()).center()
                self.assertIs(view.itemAt(pt), item)
                self.assertTrue(item.toolTip())
                view.itemDelegate().clear_clipped_tooltip()
                event = QHelpEvent(QEvent.Type.ToolTip, pt, view.viewport().mapToGlobal(pt))
                with patch.object(view.itemDelegate(), '_show_name_tip') as show:
                    view.itemDelegate().show_clipped_tooltip(view, item)
                    self.assertEqual(show.called, clipped)
                    self.app.sendEvent(view.viewport(), event)
                    show.assert_called_once()
                    self.assertIs(show.call_args.args[1], item)
                    self.assertIn(windows[0]._window_cwd, item.toolTip())
                    if clipped:
                        for offset in (2, 4, 1):
                            pos = pt + QPoint(offset, 0)
                            global_pos = view.viewport().mapToGlobal(pos)
                            self.app.sendEvent(view.viewport(), QMouseEvent(
                                QEvent.Type.MouseMove, QPointF(pos), QPointF(global_pos),
                                Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                                Qt.KeyboardModifier.NoModifier))
                            self.app.sendEvent(view.viewport(), QHelpEvent(
                                QEvent.Type.ToolTip, pos, global_pos))
                        show.assert_called_once()
            titles = {nav.window_list.item(i).text()
                      for i in range(nav.window_list.count())}
            # 我们造的两个可见窗口应出现（可能还有别的测试遗留窗口，故用子集断言）
            self.assertTrue({'NAV_T1', 'NAV_T2'}.issubset(titles) or
                            nav.window_list.count() >= 2,
                            f"导航未列出可见主窗口: {titles}")
            windows[1].hide()
            nav._compact_mode = True
            nav._refresh_window_list()
            self.assertEqual(view.count(), 1)
            item = view.item(0)
            view.setFixedWidth(95)
            self.app.processEvents()
            view.setCurrentItem(item)
            view.itemDelegate().clear_clipped_tooltip()
            pt = view.visualItemRect(item).intersected(view.viewport().rect()).center()
            for pos in (view.viewport().rect().bottomRight(), pt):
                move = QMouseEvent(QEvent.Type.MouseMove, QPointF(pos),
                                   QPointF(view.viewport().mapToGlobal(pos)), Qt.MouseButton.NoButton,
                                   Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
                self.app.sendEvent(view.viewport(), move)
            tip = view.itemDelegate()._name_tip
            self.assertTrue(tip.isVisible())
            self.assertFalse(tip.wordWrap())
            self.assertTrue(tip.text().endswith('workspace'))
            self.assertTrue(tip.windowFlags() & Qt.WindowType.WindowTransparentForInput)
            self.assertTrue(tip.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
            image = tip.grab().toImage()
            self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
            self.assertGreater(image.pixelColor(image.width() // 2, image.height() // 2).alpha(), 0)
            from PyQt6.QtCore import QRect
            visible = view.viewport().visibleRegion().boundingRect()
            list_bounds = QRect(view.viewport().mapToGlobal(visible.topLeft()), visible.size())
            self.assertFalse(tip.frameGeometry().intersects(list_bounds))
            # Filtering can remove a row without moving the cursor.
            nav.search_input.setText('no matching window')
            self.app.processEvents()
            self.assertFalse(tip.isVisible())
            view.hide()
            self.assertFalse(tip.isVisible())
            nav.deleteLater()
        finally:
            from PyQt6.QtCore import QEvent
            for w in windows:
                w.close()
                w.deleteLater()
            # 当场冲干净延迟删除：半销毁的 MainWindow 残留会在后续
            # processEvents 里段错误（CI 上曾崩掉整个测试进程）
            for _ in range(5):
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    def test_floating_edge_tab_reveals_and_preserves_panel_settings(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtWidgets import QMenu
        from i18n import t
        from window_navigator import WindowNavigatorPanel

        config = {'navigator_compact': True}  # Existing preferences from before edge hiding.
        with patch('app_config.read_config', return_value=config), patch(
                'app_config.update_config', side_effect=lambda values, **_: config.update(values)), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            embedded = WindowNavigatorPanel(embedded=True)
            self.addCleanup(embedded.deleteLater)
            tab = panel._edge_tab

            def select_option(menu, *_):
                matches = [a for a in menu.actions() if a.text() == t("window.edge_auto_hide")]
                if menu.parent() is embedded:
                    self.assertEqual(matches, [])
                    return
                action, = matches
                self.assertTrue(action.isCheckable())
                self.assertEqual(action.isChecked(), config.get('navigator_edge_auto_hide', True))
                action.trigger()

            with patch.object(QMenu, 'exec', select_option):
                embedded.settings_btn.click()
                panel.settings_btn.click()
                self.assertIs(config['navigator_edge_auto_hide'], False)
                reopened = WindowNavigatorPanel()
                self.addCleanup(reopened.deleteLater)
                self.assertFalse(reopened._edge_tab.auto_hide)
                panel.settings_btn.click()
            self.assertIs(config['navigator_edge_auto_hide'], True)
            panel.show()
            self.app.processEvents()
            area = panel.screen().availableGeometry()
            outside = area.bottomRight()
            right_x = area.width() - panel.frameGeometry().width()
            bottom_y = area.height() - panel.frameGeometry().height()
            mid_y = min(90, bottom_y // 2)
            for offset, edge in ((QPoint(80, 0), 'top'), (QPoint(0, mid_y), 'left'),
                                 (QPoint(right_x - 8, mid_y), 'right'), (QPoint(right_x + 8, mid_y), 'right'),
                                 (QPoint(80, bottom_y - 8), 'bottom'), (QPoint(80, bottom_y + 8), 'bottom')):
                panel.move(area.topLeft() + offset)
                self.app.processEvents()
                self.assertEqual(tab.edge(), edge)
                outside = area.topLeft() if edge in ("bottom", "right") else area.bottomRight()
                size = panel.size()
                with patch('window_navigator.QCursor.pos', return_value=outside):
                    with patch('window_navigator.QApplication.activePopupWidget', return_value=panel):
                        tab.check_pointer()
                        self.assertTrue(panel.isVisible())
                    tab.check_pointer()
                self.assertTrue(panel.navigator_visible())
                self.assertFalse(panel.isVisible())
                self.assertTrue(tab.isVisible())
                self.assertFalse(tab.timer.isActive())
                self.assertEqual(tab.height() if edge in ('top', 'bottom') else tab.width(), tab.THICKNESS)
                self.assertEqual(tab.width() if edge in ('top', 'bottom') else tab.height(), 72)
                self.assertEqual(getattr(tab.geometry(), edge)(), getattr(area, edge)())
                tab.reveal()
                self.assertTrue(panel.isVisible())
                self.assertFalse(tab.isVisible())
                self.assertEqual(panel.size(), size)
                self.assertEqual(getattr(panel.frameGeometry(), edge)(), getattr(area, edge)())
            panel.move(area.topLeft() + QPoint(50, 60))
            self.app.processEvents()
            self.assertFalse(tab.timer.isActive())
            panel.move(area.topLeft() + QPoint(0, 100))
            with patch('window_navigator.QCursor.pos', return_value=outside):
                tab.check_pointer()
            panel.hide()
            self.assertFalse(panel.navigator_visible())
            self.assertFalse(tab.isVisible())
            restored = WindowNavigatorPanel()
            self.addCleanup(restored.deleteLater)
            self.assertTrue(restored._edge_tab.auto_hide)
            panel.show()
            panel._set_edge_auto_hide(False)
            self.assertFalse(tab.timer.isActive())
            self.assertIs(config['navigator_edge_auto_hide'], False)
            panel.close()

    def test_scaled_x11_work_area_cannot_push_auto_hide_off_screen(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QScreen
        from window_navigator import WindowNavigatorPanel

        with patch('window_navigator.QApplication.platformName', return_value='xcb'), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive), patch(
                'app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch('app_config.update_config'):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            bounds = panel.screen().geometry()
            reported = bounds.adjusted(0, 0, 13, 8)
            tab = panel._edge_tab
            with patch.object(QScreen, 'availableGeometry', return_value=reported):
                panel.move(bounds.right() + 1 - panel.frameGeometry().width(), bounds.top() + 80)
                self.assertEqual(tab.edge(), 'right')
                with patch('window_navigator.QCursor.pos', return_value=bounds.topLeft()):
                    tab.check_pointer()
                self.assertTrue(tab.isVisible())
                self.assertFalse(panel.isVisible())
                self.assertEqual(tab.geometry().right(), bounds.right())
                self.assertTrue(bounds.contains(tab.geometry()))
                smaller_work_area = bounds.adjusted(0, 0, -30, 0)
                panel.screen().availableGeometryChanged.emit(smaller_work_area)
                self.assertEqual(tab.geometry().right(), smaller_work_area.right())
                panel.screen().availableGeometryChanged.emit(reported)
                self.assertTrue(bounds.contains(tab.geometry()))
                smaller = bounds.adjusted(0, 0, -24, -16)
                with patch.object(QScreen, 'geometry', return_value=smaller):
                    panel.screen().geometryChanged.emit(smaller)
                    self.assertEqual(tab.geometry().right(), smaller.right())
                    self.assertTrue(smaller.contains(tab.geometry()))
                panel.screen().geometryChanged.emit(bounds)
                tab.reveal()
                self.assertTrue(panel.isVisible())
                self.assertEqual(panel.frameGeometry().right(), bounds.right())
            panel.close()

    def test_revealed_panel_accepts_side_and_corner_resize(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtGui import QWindow
        from PyQt6.QtTest import QTest
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            area = panel.screen().availableGeometry()
            panel.move(area.topLeft() + QPoint(0, 60))
            tab = panel._edge_tab
            with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()):
                tab.check_pointer()
            self.assertTrue(tab.isVisible())
            # Synthetic resize events do not move the desktop pointer on Cocoa.
            pointer = patch('window_navigator.QCursor.pos', side_effect=lambda: panel.frameGeometry().center())
            pointer.start()
            self.addCleanup(pointer.stop)
            tab.reveal()
            self.app.processEvents()
            border = panel._resize_border
            for x, y in ((1, 0), (0, 1), (1, 1)):
                before = panel.size()
                point = QPoint(panel.width() - 5 if x else panel.width() // 2,
                               panel.height() - 5 if y else panel.height() // 2)
                self.assertIs(panel.childAt(point), border)
                delta = QPoint(24 * x, 18 * y)
                with patch.object(QWindow, 'startSystemResize', return_value=False):
                    QTest.mousePress(border, Qt.MouseButton.LeftButton, pos=point)
                    QTest.mouseMove(border, point + delta)
                    QTest.mouseRelease(border, Qt.MouseButton.LeftButton, pos=point + delta)
                self.assertEqual(panel.width(), before.width() + delta.x())
                self.assertEqual(panel.height(), before.height() + delta.y())
                self.assertTrue(panel.isVisible())
            frame = panel.frameGeometry()
            with patch('window_navigator.QCursor.pos', return_value=QPoint(frame.right() + 4, frame.center().y())):
                tab.check_pointer()
            self.assertTrue(panel.isVisible())
            with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()):
                tab.check_pointer()
            self.assertTrue(tab.isVisible())
            tab.reveal()
            self.assertEqual(panel.frameGeometry().size(), frame.size())
            panel.close()

    def test_x11_docked_panel_stays_visible_during_move_and_resize(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, QSize, Qt
        from PyQt6.QtGui import QWindow
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        from window_navigator import WindowNavigatorPanel

        active = Qt.ApplicationState.ApplicationActive
        inactive = Qt.ApplicationState.ApplicationInactive
        with patch.object(QApplication, 'platformName', return_value='xcb'), patch(
                'app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch.object(QApplication, 'applicationState', return_value=active) as state:
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            self.app.processEvents()
            area = panel.screen().availableGeometry()
            tab = panel._edge_tab
            for resize in (False, True):
                panel.move(area.topLeft() + QPoint(0, 60))
                tab.stow(panel.screen(), 'left', panel.frameGeometry())
                tab.reveal()
                before = panel.geometry()
                origin = panel.pos()
                target = panel._resize_border if resize else panel.title_label
                point = panel.rect().bottomRight() - QPoint(3, 3) if resize else target.rect().center()
                delta = QPoint(30, 25)
                with patch.object(QWindow, 'startSystemResize', return_value=True) as native_resize:
                    QTest.mousePress(target, Qt.MouseButton.LeftButton, pos=point)
                    native_resize.assert_not_called()
                    with patch.object(tab, 'mouse_buttons_down', return_value=False), patch(
                            'window_navigator.QCursor.pos', return_value=area.bottomRight()):
                        tab.check_pointer()
                        state.return_value = inactive
                        panel._sync_floating_visibility(inactive)
                        self.assertTrue(panel.isVisible())
                        self.assertFalse(tab.isVisible())
                    state.return_value = active
                    QTest.mouseMove(target, point + delta)
                    QTest.mouseRelease(target, Qt.MouseButton.LeftButton, pos=point + delta)
                self.assertFalse(panel._client_drag_active())
                if resize:
                    self.assertEqual(panel.size(), before.size() + QSize(delta.x(), delta.y()))
                else:
                    self.assertEqual(panel.pos(), origin + delta)
            panel.close()

    def test_explicit_show_waits_for_first_visit_and_edge_handle_accepts_clicks(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QEvent, QPoint, Qt
        from PyQt6.QtTest import QTest
        from i18n import t
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch('window_navigator.QApplication.applicationState',
                                                  return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show_floating()
            area = panel.screen().availableGeometry()
            panel.move(area.topLeft() + QPoint(85, 0))
            tab = panel._edge_tab
            with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()):
                tab.check_pointer()
                self.assertTrue(panel.isVisible())
            with patch('window_navigator.QCursor.pos', return_value=panel.geometry().center()):
                tab.check_pointer()
            with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()):
                self.app.sendEvent(panel, QEvent(QEvent.Type.Leave))
            self.assertTrue(tab.isVisible())
            self.assertEqual(tab.accessibleName(), t('window.navigator_title'))
            QTest.mouseClick(tab, Qt.MouseButton.LeftButton)
            self.assertTrue(panel.isVisible())
            self.assertFalse(tab.isVisible())
            panel.close()

    def test_stowed_tab_detects_nearby_pointer_without_enter_event(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch('window_navigator.QApplication.applicationState',
                                                   return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            self.app.processEvents()
            area = panel.screen().availableGeometry()
            tab = panel._edge_tab
            right_x = area.width() - panel.frameGeometry().width()
            bottom_y = area.height() - panel.frameGeometry().height()
            mid_y = min(90, bottom_y // 2)
            for offset, inward in ((QPoint(80, 0), QPoint(0, 1)), (QPoint(0, mid_y), QPoint(1, 0)),
                                   (QPoint(right_x, mid_y), QPoint(-1, 0)), (QPoint(80, bottom_y), QPoint(0, -1))):
                panel.move(area.topLeft() + offset)
                outside = area.topLeft() if inward.x() < 0 or inward.y() < 0 else area.bottomRight()
                with patch('window_navigator.QCursor.pos', return_value=outside):
                    tab.check_pointer()
                self.assertTrue(tab.hover_timer.isActive())
                handle = tab.geometry()
                axis = QPoint(0, 1) if inward.x() else QPoint(1, 0)
                first = handle.topLeft() - axis * 4
                last = handle.bottomRight() + axis * (32 if inward.x() else 4)
                for point, matches in ((first - axis, False), (first, True),
                                       (last, True), (last + axis, False)):
                    self.assertEqual(tab.in_hover_target(point, tab.docked_edge), matches)
                edge_point = handle.center()
                if inward.x():
                    edge_point.setX(handle.left() if inward.x() > 0 else handle.right())
                else:
                    edge_point.setY(handle.top() if inward.y() > 0 else handle.bottom())
                for distance, should_reveal in ((35, False), (33, False), (32, True)):
                    point = edge_point + inward * distance
                    self.assertFalse(tab.geometry().contains(point))
                    with patch('window_navigator.QCursor.pos', return_value=point):
                        with patch('window_navigator.QApplication.activePopupWidget', return_value=panel):
                            tab.check_edge_hover()
                            self.assertFalse(panel.isVisible())
                        tab.check_edge_hover()
                    self.assertEqual(panel.isVisible(), should_reveal)
                self.assertFalse(tab.hover_timer.isActive())
                with patch('window_navigator.QCursor.pos', return_value=outside) as cursor, patch(
                        'window_navigator.time.monotonic', return_value=10.0) as now:
                    tab.check_pointer()
                    now.return_value = 10.10
                    tab.check_pointer()
                    self.assertTrue(panel.isVisible())
                    cursor.return_value = handle.center()
                    tab.check_pointer()
                    cursor.return_value = outside
                    now.return_value = 10.15
                    tab.check_pointer()
                    self.assertTrue(panel.isVisible())
                    now.return_value = 10.28
                    tab.check_pointer()
                    self.assertTrue(tab.isVisible())
                    tab.reveal()
            with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()):
                tab.check_pointer()
            panel.hide()
            tab._sync_hover_timer()
            self.assertFalse(tab.hover_timer.isActive())
            self.assertFalse(panel.navigator_visible())

    def test_cocoa_list_exit_keeps_click_monitor_until_queued_click_can_run(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QEvent, Qt
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={}), patch('app_config.update_config'), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            tab = panel._edge_tab
            outside = panel.frameGeometry().bottomRight() + panel.rect().center()
            viewport = panel.window_list.viewport()
            with patch.object(tab, '_remove_title_monitor', lambda: None), patch.object(
                    tab, 'edge', return_value='right'), patch.object(tab, 'stow') as stow, patch(
                    'window_navigator.QCursor.pos', return_value=outside) as cursor, patch(
                    'window_navigator.time.monotonic', return_value=10.0) as now:
                panel.eventFilter(viewport, QEvent(QEvent.Type.Enter))
                panel.eventFilter(viewport, QEvent(QEvent.Type.Leave))
                tab.check_pointer()
                stow.assert_not_called()
                # Returning to the list cancels the pending dismissal.
                cursor.return_value = panel.frameGeometry().center()
                tab.check_pointer()
                cursor.return_value = outside
                now.return_value += 0.2
                tab.check_pointer()
                stow.assert_not_called()
                now.return_value += tab.HOVER_EXIT_DELAY + 0.01
                tab.check_pointer()
                stow.assert_called_once()
            panel.hide()
            self.assertFalse(tab._cocoa_list_visit)

    def test_top_hover_survives_brief_exits_then_stows_after_leaving(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={}), patch('app_config.update_config'), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            tab = panel._edge_tab
            screen = panel.screen()
            outside = screen.availableGeometry().bottomRight()
            with patch('window_navigator.QCursor.pos', return_value=outside) as cursor:
                tab.stow(screen, 'top', panel.frameGeometry())
                handle = tab.geometry().center()
                cursor.return_value = handle
                tab.check_edge_hover()
                self.assertTrue(panel.isVisible())
                with patch('window_navigator.time.monotonic', return_value=10.0) as now:
                    # Native frames can shift while the panel replaces its handle.
                    # Even after the exit delay, the stationary visit still owns it.
                    with patch.object(panel, 'frameGeometry', return_value=panel.frameGeometry().translated(300, 0)), patch.object(
                            tab, 'geometry', return_value=tab.geometry().translated(300, 0)):
                        for _ in range(3):
                            now.return_value += 0.25
                            tab.check_pointer()
                            self.assertTrue(panel.isVisible())
                    for _ in range(8):
                        cursor.return_value = outside
                        tab.check_pointer()
                        self.assertTrue(panel.isVisible())
                        cursor.return_value = handle
                        now.return_value += 0.032
                        tab.check_pointer()
                        now.return_value += 0.032
                    cursor.return_value = outside
                    tab.check_pointer()
                    now.return_value += 0.25
                    tab.check_pointer()
                    self.assertTrue(tab.isVisible())
                    cursor.return_value = handle
                    tab.check_edge_hover()
                    self.assertTrue(panel.isVisible())
            panel.close()

    def test_moving_revealed_panel_releases_old_top_hover_point(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtGui import QMoveEvent
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={}), patch('app_config.update_config'), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            tab = panel._edge_tab
            screen = panel.screen()
            area = screen.availableGeometry()
            panel.move(area.topLeft())
            with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()) as cursor:
                tab.stow(screen, 'top', panel.frameGeometry())
                cursor.return_value = tab.geometry().center()
                tab.check_edge_hover()
                self.assertTrue(panel.isVisible())
                with patch.object(QMoveEvent, 'spontaneous', return_value=True), patch(
                        'window_navigator.QApplication.platformName', return_value='xcb'):
                    panel.move(tab._reveal_position + QPoint(100, 20))
                    self.assertTrue(tab._placement_timer.isActive())
                    panel.move(tab._reveal_position)
                    tab._placement_timer.timeout.emit()
                    self.assertEqual(tab.revealed_anchor, (screen, 'top'))
                # A one-pixel decoration adjustment on scaled X11 is still
                # the same visit. A move across the screen ends that visit.
                panel.move(tab._reveal_position + QPoint(1, 0))
                self.assertEqual(tab._hover_origin, cursor.return_value)
                self.assertEqual(tab.revealed_anchor, (screen, 'top'))
                # On small scaled desktops, right-aligning the panel can still
                # cover its old handle. Move beyond the previous hover point.
                x = max(area.right() - panel.width() - 24, cursor.return_value.x() + 24)
                panel.move(QPoint(x, area.top()))
                self.assertFalse(panel.frameGeometry().contains(cursor.return_value))
                tab.check_pointer()
                self.assertTrue(tab.isVisible())
            panel.close()

    def test_floating_geometry_with_inaccessible_top_keeps_default_size(self):
        from unittest.mock import patch
        from window_navigator import WindowNavigatorPanel

        area = self.app.primaryScreen().availableGeometry()
        saved = [area.left(), area.top() - 114, 1854, 1002]
        with patch('app_config.read_config', return_value={'navigator_geometry': saved}):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            self.assertEqual((panel.width(), panel.height()), (250, 300))

    def test_wayland_restored_coordinates_do_not_stow_a_compositor_placed_panel(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        with patch('window_navigator.QApplication.platformName', return_value='wayland'), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive), patch(
                'app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch('app_config.update_config'):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            screen = panel.screen()
            panel.move(screen.availableGeometry().topLeft())
            panel.show_floating(wait_for_visit=False)
            with patch('window_navigator.QCursor.pos', return_value=screen.availableGeometry().bottomRight()):
                panel._edge_tab.check_pointer()
            self.assertTrue(panel.isVisible())
            self.assertFalse(panel._edge_tab.timer.isActive())
            panel.close()

    def test_floating_panel_and_edge_handle_follow_application_activation(self):
        import time
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        active = Qt.ApplicationState.ApplicationActive
        inactive = Qt.ApplicationState.ApplicationInactive
        with patch('window_navigator.QApplication.applicationState', return_value=active) as state, patch(
                'window_navigator.time', wraps=time) as clock:
            clock.monotonic.return_value = 100.
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            tab = panel._edge_tab
            panel.show_floating()
            for docked in (False, True):
                if docked:
                    tab.stow(panel.screen(), 'right', panel.frameGeometry())
                surface = tab if docked else panel
                geometry = surface.geometry()
                for _ in range(3):
                    # Independent switches. Rapid activation bursts have their
                    # own delayed recovery tests in test_navigator_terminal_focus.
                    clock.monotonic.return_value += 1
                    state.return_value = inactive
                    self.app.applicationStateChanged.emit(inactive)
                    tab.check_edge_hover()
                    tab.reveal()
                    self.assertTrue(panel.navigator_visible())
                    self.assertFalse(panel.isVisible())
                    self.assertFalse(tab.isVisible())
                    self.assertFalse(tab.hover_timer.isActive())
                    state.return_value = active
                    self.app.applicationStateChanged.emit(active)
                    self.assertTrue(surface.isVisible())
                    self.assertEqual(surface.geometry(), geometry)
                    self.assertEqual(tab.hover_timer.isActive(), docked)
            state.return_value = inactive
            self.app.applicationStateChanged.emit(inactive)
            panel.hide()
            state.return_value = active
            self.app.applicationStateChanged.emit(active)
            self.assertFalse(panel.navigator_visible())

    def test_floating_panel_tracks_terminal_visibility_while_inactive(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from window_navigator import WindowNavigatorPanel

        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        panel.move(panel.screen().availableGeometry().center())
        with patch('window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            panel.show_floating()
            QTest.qWait(50)
        tab = panel._edge_tab
        geometry = panel.frameGeometry()
        # This test drives inactive state explicitly while the native test app is active.
        self.app.applicationStateChanged.disconnect(tab._application_state_changed)
        with patch('window_navigator.QApplication.platformName', return_value='cocoa'), patch(
                'window_navigator.QApplication.applicationState',
                return_value=Qt.ApplicationState.ApplicationInactive), patch(
                'window_navigator.QApplication.screens', return_value=[panel.screen(), object()]), patch.object(
                tab, '_can_show_in_background', return_value=True) as elsewhere, patch.object(
                panel, 'raise_') as raised:
            panel._sync_floating_visibility(Qt.ApplicationState.ApplicationInactive)
            self.assertTrue(panel.isVisible())
            self.assertTrue(tab._background_timer.isActive())
            # Simulate a click while the terminal is already inactive. The
            # first window list is stale, the next contains the raised window.
            tab._background_settle.stop()
            tab._background_timer.setInterval(60000)
            elsewhere.reset_mock()
            elsewhere.side_effect = lambda: elsewhere.call_count == 1
            tab._queue_background_order_check()
            self.app.processEvents()
            self.assertTrue(panel.isVisible())
            for _ in range(100):
                if not panel.isVisible():
                    break
                QTest.qWait(10)
            self.assertFalse(panel.isVisible())
            elsewhere.side_effect = None
            # A stale exposed frame during app switching must not flash the panel.
            elsewhere.return_value = True
            tab.sync_background_visibility()
            self.assertFalse(panel.isVisible())
            elsewhere.return_value = False
            tab.sync_background_visibility()
            self.assertFalse(tab._background_reveal.isActive())
            for visible in (False, True, False, True):
                elsewhere.return_value = visible
                tab.sync_background_visibility()
                if visible:
                    self.assertFalse(panel.isVisible())
                    for _ in range(100):
                        if panel.isVisible():
                            break
                        QTest.qWait(10)
                self.assertEqual(panel.isVisible(), visible)
                self.assertEqual(panel.frameGeometry(), geometry)
            raised.assert_not_called()
            panel.hide()
            tab.sync_background_visibility()
            self.assertFalse(panel.isVisible())
            self.assertFalse(tab._background_timer.isActive())
            self.assertFalse(tab._background_settle.isActive())
            self.assertIsNone(tab._click_monitor)

    def test_background_panel_respects_visible_window_order(self):
        from PyQt6.QtCore import QRect
        from window_navigator import _NavigatorEdgeTab

        screen = QRect(-1000, 0, 1000, 800)
        panel = QRect(-300, 200, 250, 300)
        def window(number, rect, pid):
            return dict(kCGWindowNumber=number, kCGWindowOwnerPID=pid, kCGWindowLayer=0,
                        kCGWindowBounds=dict(X=rect.x(), Y=rect.y(), Width=rect.width(), Height=rect.height()))
        terminal = window(1, screen, os.getpid())
        external = window(2, QRect(0, 0, 1000, 800), -1)
        covering = window(3, panel, -1)
        beside = window(4, QRect(-980, 100, 200, 300), -1)
        for scene, expected in (([external, terminal], True), ([external], False),
                                ([external, covering, terminal], False), ([external, terminal, covering], True),
                                ([external, beside, terminal], True)):
            self.assertEqual(_NavigatorEdgeTab._terminal_visible_behind_panel(scene, {1}, screen, panel), expected)

    def test_background_handle_checks_its_own_display_after_click_elsewhere(self):
        from unittest.mock import Mock, patch
        from PyQt6.QtCore import QRect
        import main_window
        from window_navigator import WindowNavigatorPanel

        screen = QRect(-1000, 0, 1000, 800)
        other = QRect(0, 0, 1000, 800)
        handle = QRect(-25, 300, 25, 72)
        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        tab = panel._edge_tab
        dock = Mock()
        dock.geometry.return_value = screen
        tab.docked_screen = dock
        self.addCleanup(setattr, tab, "docked_screen", None)
        tab.geometry = Mock(return_value=handle)
        panel.screen = Mock(return_value=dock)
        panel.frameGeometry = Mock(return_value=QRect(-300, 150, 300, 450))
        appkit, quartz, objc = Mock(), Mock(), Mock()
        appkit.NSApplication.sharedApplication().isHidden.return_value = False
        appkit.NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier.return_value = -1
        quartz.kCGWindowListOptionOnScreenOnly = 1
        quartz.kCGWindowListExcludeDesktopElements = 16
        objc.objc_object().window().windowNumber.return_value = 1
        widget = Mock(spec=main_window.MainWindow)
        widget.isMinimized.return_value = False
        widget.winId.return_value = 1

        def window(number, rect, pid):
            return dict(kCGWindowNumber=number, kCGWindowOwnerPID=pid, kCGWindowLayer=0,
                        kCGWindowBounds=dict(X=rect.x(), Y=rect.y(), Width=rect.width(), Height=rect.height()))

        clicked = window(2, other, -1)
        terminal = window(1, screen, os.getpid())
        browser = window(3, screen, -2)
        with patch.dict('sys.modules', AppKit=appkit, Quartz=quartz, objc=objc), patch(
                'window_navigator.QApplication.topLevelWidgets', return_value=[widget]), patch(
                'window_navigator.QApplication.screenAt', return_value=object()):
            for scene, expected in (
                    ([browser, terminal], False),
                    ([dict(browser, kCGWindowOwnerPID=-1), terminal], False),
                    ([window(4, QRect(-900, 50, 500, 500), -2), terminal], False),
                    ([], False),
                    ([terminal, browser], True),
                    ([dict(browser, kCGWindowAlpha=0), terminal], True)):
                with self.subTest(scene=scene):
                    quartz.CGWindowListCopyWindowInfo.return_value = [clicked, *scene]
                    self.assertEqual(tab._can_show_in_background(), expected)
                    # The window order can change between two hover polls.
                    self.assertEqual(tab._can_show_in_background(check_panel=True), expected)
            # A separate foreground window can also move back to this display
            # without overlapping the panel.
            quartz.CGWindowListCopyWindowInfo.return_value = [
                window(5, QRect(-950, 0, 100, 100), -1), terminal]
            self.assertFalse(tab._can_show_in_background(check_panel=True))

    def test_background_edge_tab_tracks_other_display_without_raising(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        panel.show()
        tab = panel._edge_tab
        screen = panel.screen()
        tab.stow(screen, 'right', panel.frameGeometry())
        with patch('window_navigator.QApplication.platformName', return_value='cocoa'), patch(
                'window_navigator.QApplication.applicationState',
                return_value=Qt.ApplicationState.ApplicationInactive), patch(
                'window_navigator.QApplication.screens', return_value=[screen, object()]), patch.object(
                tab, '_can_show_in_background', return_value=True) as other, patch.object(
                tab, 'raise_') as raise_tab:
            panel._sync_floating_visibility(Qt.ApplicationState.ApplicationInactive)
            self.assertTrue(tab.isVisible())
            self.assertFalse(panel.isVisible())
            self.assertTrue(tab._background_timer.isActive())
            self.assertTrue(tab.hover_timer.isActive())
            for elsewhere in (False, True, False, True):
                other.return_value = elsewhere
                tab.sync_background_visibility()
                self.assertEqual(tab.isVisible(), elsewhere)
                self.assertEqual(tab.hover_timer.isActive(), elsewhere)
            # A rapid application switch must not leave a stale tool on top
            # during the half-second wait for activation events to settle.
            tab._focus_settle.start()
            other.return_value = False
            tab._application_state_changed(Qt.ApplicationState.ApplicationInactive)
            self.assertFalse(tab.isVisible())
            self.assertFalse(tab.hover_timer.isActive())
            tab._focus_settle.stop()
            other.return_value = True
            tab._finish_focus_change()
            self.assertTrue(tab.isVisible())
            raise_tab.assert_not_called()
            panel.hide()
            self.assertFalse(tab._background_timer.isActive())
            self.assertFalse(tab.isVisible())

    def test_background_handle_hover_opens_and_retracts_without_activation(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtGui import QMoveEvent
        from PyQt6.QtTest import QSignalSpy
        from window_navigator import WindowNavigatorPanel

        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        panel.show()
        tab = panel._edge_tab
        screen = panel.screen()
        inactive = Qt.ApplicationState.ApplicationInactive
        self.app.applicationStateChanged.disconnect(tab._application_state_changed)
        with patch('window_navigator._navigator_cursor_pos', return_value=screen.geometry().center()) as cursor:
            tab.stow(screen, 'right', panel.frameGeometry())
            with patch('window_navigator.QApplication.platformName', return_value='cocoa'), patch(
                    'window_navigator.QApplication.applicationState', return_value=inactive), patch(
                    'window_navigator.QApplication.screens', return_value=[screen, screen]), patch.object(
                    tab, '_can_show_in_background', return_value=True) as allowed, patch.object(
                    panel, 'raise_') as raised, patch.object(panel, 'activateWindow') as activated, patch(
                    'window_navigator._configure_passive_panel'):
                panel._sync_floating_visibility(inactive)
                cursor.return_value = tab.geometry().center()
                with patch.object(tab, 'mouse_buttons_down', return_value=True):
                    tab._poll_edge()
                    self.assertFalse(panel.isVisible())
                tab._poll_edge()
                self.assertTrue(panel.isVisible())
                self.assertFalse(tab.isVisible())
                self.assertTrue(tab.timer.isActive())
                cursor.return_value = screen.geometry().topLeft()
                tab.check_pointer()
                tab._outside_since = 0
                tab.check_pointer()
                self.assertFalse(panel.isVisible())
                self.assertTrue(tab.isVisible())
                self.assertTrue(tab.hover_timer.isActive())
                cursor.return_value = tab.geometry().center()
                changes = QSignalSpy(tab.windowHandle().visibleChanged)

                def covered(*, check_panel=False):
                    return not check_panel and tab.docked_screen is not None

                allowed.side_effect = covered
                tab._poll_edge()
                self.assertEqual(list(changes), [])
                self.assertFalse(panel.isVisible())
                self.assertTrue(tab.isVisible())
                # Pointer polls must not enumerate windows on every tick.
                allowed.reset_mock()
                for _ in range(10):
                    tab._poll_edge()
                allowed.assert_not_called()
                cursor.return_value = screen.geometry().center()
                allowed.side_effect = None
                tab.sync_background_visibility()
                tab._poll_edge()
                self.assertFalse(panel.isVisible())
                self.assertEqual(list(changes), [])
                cursor.return_value = tab.geometry().center()
                allowed.side_effect = covered
                tab._poll_edge()
                tab.sync_background_visibility()
                tab._poll_edge()
                self.assertEqual(list(changes), [])
                allowed.side_effect = None
                tab.sync_background_visibility()
                with patch.object(tab, 'mouse_buttons_down', return_value=True):
                    tab._poll_edge()
                    self.assertFalse(panel.isVisible())
                show = panel.show

                def show_with_inset():
                    show()
                    with patch.object(QMoveEvent, 'spontaneous', return_value=True):
                        panel.move(tab._reveal_position - QPoint(100, 0))

                with patch.object(panel, 'show', side_effect=show_with_inset):
                    tab._poll_edge()
                self.assertTrue(panel.isVisible())
                self.assertEqual(panel.pos(), tab._reveal_position)
                self.assertEqual(tab._hover_origin, cursor.return_value)
                self.assertEqual(list(changes), [[False]])
                # A new obstruction may also arrive after the panel opens.
                allowed.side_effect = covered
                tab.sync_background_visibility()
                self.assertTrue(tab.isVisible())
                self.assertFalse(panel.isVisible())
                allowed.side_effect = None
                tab.sync_background_visibility()
                tab._poll_edge()
                self.assertTrue(panel.isVisible())
                raised.assert_not_called()
                activated.assert_not_called()
                with patch('window_navigator.QApplication.applicationState',
                           return_value=Qt.ApplicationState.ApplicationActive):
                    panel._sync_floating_visibility(Qt.ApplicationState.ApplicationActive)
                    self.assertTrue(panel.isVisible())
                    self.assertTrue(tab.timer.isActive())
                    self.assertFalse(tab._background_timer.isActive())
                    self.assertFalse(tab.hover_timer.isActive())
                    panel.hide()

    def test_hover_exit_survives_deactivation_and_repeated_focus_changes(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        active = Qt.ApplicationState.ApplicationActive
        inactive = Qt.ApplicationState.ApplicationInactive
        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        tab = panel._edge_tab
        self.app.applicationStateChanged.disconnect(tab._application_state_changed)
        screen = panel.screen()
        with patch('window_navigator.QApplication.applicationState', return_value=active) as state, patch(
                'window_navigator._navigator_cursor_pos', return_value=screen.geometry().center()) as cursor:
            panel.show()
            tab.stow(screen, 'right', panel.frameGeometry())
            cursor.return_value = tab.geometry().center()
            tab._poll_edge()
            self.assertTrue(panel.isVisible())
            self.assertTrue(tab.timer.isActive())
            with patch('window_navigator.QApplication.platformName', return_value='cocoa'), patch(
                    'window_navigator.QApplication.screens', return_value=[screen, screen]), patch.object(
                    tab, '_can_show_in_background', return_value=True), patch(
                    'window_navigator._configure_passive_panel'):
                for current in (inactive, active, inactive, inactive):
                    state.return_value = current
                    panel._sync_floating_visibility(current)
                    self.assertTrue(tab.timer.isActive())
                    tab.check_pointer()
                    self.assertTrue(panel.isVisible())
                cursor.return_value = screen.geometry().topLeft()
                tab.check_pointer()
                tab._outside_since = 0
                tab.check_pointer()
                self.assertFalse(panel.isVisible())
                self.assertTrue(tab.isVisible())
                self.assertTrue(tab.hover_timer.isActive())
                panel.hide()

    def test_activation_only_resumes_a_blocked_handle_visit(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        active = Qt.ApplicationState.ApplicationActive
        inactive = Qt.ApplicationState.ApplicationInactive
        resumed = ('covered', 'refresh', 'focus burst', 'repeat', 'back to inactive')
        for case in (*resumed, 'ordinary', 'left', 'hidden', 'moved'):
            with self.subTest(case=case):
                panel = WindowNavigatorPanel()
                self.addCleanup(panel.deleteLater)
                self.app.applicationStateChanged.disconnect(panel._edge_tab._application_state_changed)
                tab = panel._edge_tab
                screen = panel.screen()
                with patch('window_navigator.QApplication.applicationState', return_value=active) as state, patch(
                        'window_navigator._navigator_cursor_pos', return_value=screen.geometry().center()) as cursor:
                    panel.show()
                    tab.stow(screen, 'right', panel.frameGeometry())
                    target = tab.geometry().center()
                    with patch('window_navigator.QApplication.platformName', return_value='cocoa'), patch(
                            'window_navigator.QApplication.screens', return_value=[screen, screen]), patch.object(
                            tab, '_can_show_in_background', side_effect=lambda check_panel=False: not check_panel) as allowed:
                        state.return_value = inactive
                        panel._sync_floating_visibility(inactive)
                        cursor.return_value = target
                        if case != 'ordinary':
                            tab._poll_edge()
                            self.assertTrue(tab._background_hover_blocked)
                        if case == 'refresh':
                            tab.sync_background_visibility()
                        elif case == 'left':
                            cursor.return_value = screen.geometry().center()
                            tab._poll_edge()
                            cursor.return_value = target
                        elif case == 'hidden':
                            tab.hide()
                        elif case == 'moved':
                            tab.move(tab.x(), tab.y() + 5)
                        state.return_value = active
                        if case == 'focus burst':
                            tab._focus_settle.start()
                            tab._application_state_changed(active)
                            tab._focus_settle.stop()
                            tab._finish_focus_change()
                        if case == 'back to inactive':
                            panel._sync_floating_visibility(active)
                            state.return_value = inactive
                            allowed.side_effect = None
                            allowed.return_value = True
                            panel._sync_floating_visibility(inactive)
                            tab._poll_edge()
                            self.assertTrue(panel.isVisible())
                            panel.hide()
                            continue
                    if case != 'focus burst':
                        panel._sync_floating_visibility(active)
                    if case == 'repeat':
                        panel._sync_floating_visibility(active)
                    self.assertFalse(panel.isVisible())
                    tab._poll_edge()
                    self.assertEqual(panel.isVisible(), case in resumed)
                    panel.hide()

    def test_delayed_handle_enter_respects_current_pointer_position(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, QPointF, Qt
        from PyQt6.QtGui import QEnterEvent
        from window_navigator import WindowNavigatorPanel

        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        panel.show()
        tab = panel._edge_tab
        work = panel.screen().availableGeometry()
        with patch('window_navigator.QApplication.applicationState',
                   return_value=Qt.ApplicationState.ApplicationActive), patch(
                       'window_navigator.QCursor.pos', return_value=work.center()) as cursor:
            tab.stow(panel.screen(), 'left', panel.frameGeometry())
            handle = tab.geometry().center()
            local = QPointF(tab.mapFromGlobal(handle))
            for current, should_open in ((QPoint(work.left() + 40, handle.y()), False), (handle, True)):
                self.app.postEvent(tab, QEnterEvent(local, local, QPointF(handle)))
                cursor.return_value = current
                self.app.sendPostedEvents(tab, QEnterEvent.Type.Enter)
                self.assertEqual(panel.isVisible(), should_open)

    def test_x11_and_windows_side_handles_align_with_panel_top(self):
        for backend in ('xcb', 'windows'):
            with self.subTest(backend=backend):
                self._check_side_handle_alignment(backend)

    def _check_side_handle_alignment(self, backend):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtWidgets import QApplication
        from window_navigator import WindowNavigatorPanel, _navigator_work_area

        with patch.object(QApplication, 'platformName', return_value=backend), patch.object(
                QApplication, 'applicationState', return_value=Qt.ApplicationState.ApplicationActive), patch(
                'app_config.read_config', return_value={}), patch('app_config.update_config'):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            tab = panel._edge_tab
            screen = panel.screen()
            area = _navigator_work_area(screen)
            panel.resize(panel.width(), min(panel.height(), area.height() // 2))
            for edge in ('left', 'right'):
                for dropped in (False, True):
                    with self.subTest(edge=edge, dropped=dropped):
                        panel.show()
                        frame = panel.frameGeometry()
                        frame.moveTop(area.top() + 30)
                        if edge == 'left':
                            frame.moveLeft(area.left())
                        else:
                            frame.moveRight(area.right())
                        panel.move(frame.topLeft())
                        release = QPoint(getattr(area, edge)(), frame.bottom())
                        with patch('window_navigator.QCursor.pos', return_value=release):
                            tab.stow(screen, edge, panel.frameGeometry(), dropped=dropped)
                        self.assertEqual(tab.geometry().top(), frame.top())
                        self.assertEqual(getattr(tab.geometry(), edge)(), getattr(area, edge)())

                        work = area.adjusted(0, 45, 0, 0)
                        tab.place_on_edge(work)
                        self.assertEqual(tab.geometry().top(), work.top())
                        with patch('window_navigator.QCursor.pos', return_value=tab.geometry().center()):
                            tab.check_edge_hover()
                        self.assertTrue(panel.isVisible())
                        self.assertEqual(panel.frameGeometry().top(), work.top())
                        outside = area.bottomRight() if edge == 'left' else area.bottomLeft()
                        with patch('window_navigator.QCursor.pos', return_value=outside), patch(
                                'window_navigator.time.monotonic', return_value=10.0) as now:
                            tab.check_pointer()
                            now.return_value += 0.13
                            tab.check_pointer()
                        self.assertTrue(tab.isVisible())
                        self.assertFalse(panel.isVisible())
                        self.assertEqual(tab.docked_edge, edge)
                        self.assertEqual(tab.geometry().top(), work.top())
            panel.close()

    def test_x11_side_handle_keeps_its_anchor_while_the_frame_is_restored(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtGui import QMoveEvent
        from PyQt6.QtWidgets import QApplication
        from window_navigator import WindowNavigatorPanel, _navigator_work_area

        cocoa = QApplication.platformName() == 'cocoa'
        with patch.object(QApplication, 'platformName', return_value='xcb'), patch.object(
                QApplication, 'applicationState', return_value=Qt.ApplicationState.ApplicationActive), patch(
                'app_config.read_config', return_value={}), patch('app_config.update_config'):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            if cocoa:
                # Emulate the undecorated X11 client without an extra Cocoa title bar.
                panel.setWindowFlag(Qt.WindowType.FramelessWindowHint)
            panel.show()
            tab = panel._edge_tab
            screen = panel.screen()
            area = _navigator_work_area(screen)
            outside = area.bottomRight()
            panel.move(area.topLeft())

            with patch('window_navigator.QCursor.pos', return_value=outside):
                tab.stow(screen, 'left', panel.frameGeometry())
                client_position = area.topLeft() + QPoint(1, 22)
                tab._reveal_client_position = client_position
                with patch.object(panel, 'frameGeometry', side_effect=panel.geometry), patch.object(
                        panel, 'move', wraps=panel.move) as move:
                    tab.reveal()
                    move.assert_called_once_with(client_position)
                with patch.object(QMoveEvent, 'spontaneous', return_value=True):
                    panel.move(area.topLeft())
                    panel.move(client_position)
                    self.assertTrue(tab._placement_timer.isActive())
                    tab._placement_timer.timeout.emit()
                self.assertEqual(tab.revealed_anchor, (screen, 'left'))

                with patch.object(panel, 'move', wraps=panel.move) as move:
                    tab.check_pointer()
                    self.assertEqual(tab.docked_edge, 'left')
                    self.assertEqual(tab.geometry().top(), area.top())
                    tab.reveal()
                    self.assertTrue(panel.isVisible())
                    move.assert_not_called()
                with patch.object(QMoveEvent, 'spontaneous', return_value=True):
                    # The WM may map the decorated window with a misplaced frame.
                    panel.move(area.topLeft() - QPoint(0, 22))
                    tab._placement_timer.timeout.emit()
                self.assertEqual(panel.pos(), area.topLeft())
                self.assertEqual(tab.revealed_anchor, (screen, 'left'))
                with patch.object(QMoveEvent, 'spontaneous', return_value=True):
                    panel.move(area.topLeft() + QPoint(64, 32))
                    tab._placement_timer.timeout.emit()
                self.assertIsNone(tab.revealed_anchor)
                self.assertIsNone(tab.edge())
            panel.close()

    def test_one_point_return_after_leaving_right_edge_reveals_panel(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch('window_navigator.QApplication.applicationState',
                                                   return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            area = panel.screen().availableGeometry()
            frame = panel.frameGeometry()
            frame.moveRight(area.right())
            frame.moveTop(area.top() + 30)
            panel.move(frame.topLeft())
            tab = panel._edge_tab
            with patch('window_navigator.QCursor.pos', return_value=area.center()):
                tab.stow(panel.screen(), 'right', panel.frameGeometry())
            handle = tab.geometry()
            boundary = QPoint(handle.right() - 20, handle.bottom() + 32)
            with patch('window_navigator.QCursor.pos', return_value=boundary + QPoint(0, 1)):
                tab.check_edge_hover()
                self.assertFalse(panel.isVisible())
            with patch('window_navigator.QCursor.pos', return_value=boundary):
                tab.check_edge_hover()
                self.assertTrue(panel.isVisible())
            inside = QPoint(handle.left() - 3, handle.center().y())
            outside = inside - QPoint(1, 0)
            with patch('window_navigator.QCursor.pos', return_value=inside) as cursor:
                tab.stow(panel.screen(), 'right', panel.frameGeometry(), dropped=True)
                tab.check_edge_hover()
                self.assertFalse(panel.isVisible())
                cursor.return_value = outside
                tab.check_edge_hover()
                self.assertFalse(panel.isVisible())
                cursor.return_value = inside
                tab.check_edge_hover()
                self.assertTrue(panel.isVisible())
            panel.close()

    def test_rounded_outer_edge_reveals_handle_but_not_across_displays(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtGui import QScreen
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch('window_navigator.QApplication.applicationState',
                                                   return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            screen = panel.screen()
            bounds = screen.geometry()
            tab = panel._edge_tab
            with patch.object(QScreen, 'availableGeometry', return_value=bounds), patch(
                    'window_navigator.QCursor.pos', return_value=bounds.center()) as cursor:
                for edge, step in [('right', QPoint(1, 0)), ('bottom', QPoint(0, 1))]:
                    panel.show()
                    frame = panel.frameGeometry()
                    frame.moveCenter(bounds.center())
                    cursor.return_value = bounds.center()
                    tab.stow(screen, edge, frame)
                    point = tab.geometry().center()
                    if edge == 'right':
                        point.setX(bounds.right())
                    else:
                        point.setY(bounds.bottom())
                    cursor.return_value = point + step
                    with patch('window_navigator.QApplication.screenAt', return_value=screen):
                        tab.check_edge_hover()
                        self.assertFalse(panel.isVisible())
                    with patch('window_navigator.QApplication.screenAt', return_value=None):
                        cursor.return_value = point + step * 2
                        tab.check_edge_hover()
                        self.assertFalse(panel.isVisible())
                        cursor.return_value = point + step
                        tab.check_edge_hover()
                        self.assertTrue(panel.isVisible())
                        tab.check_pointer()
                        self.assertTrue(panel.isVisible())
            panel.close()

    def test_corner_hover_extensions_stop_at_the_work_area(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtGui import QScreen
        from window_navigator import WindowNavigatorPanel

        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        tab = panel._edge_tab
        screen = panel.screen()
        work = screen.availableGeometry().adjusted(40, 0, 0, -40)
        with patch.object(QScreen, 'availableGeometry', return_value=work), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            for edge in ('left', 'right', 'top', 'bottom'):
                panel.show()
                corner = work.bottomRight() if edge == 'right' else work.bottomLeft()
                if edge == 'top':
                    corner = work.topLeft()
                frame = panel.frameGeometry()
                frame.moveCenter(corner)
                with patch('window_navigator.QCursor.pos', return_value=corner) as cursor:
                    tab.stow(screen, edge, frame, dropped=True)
                    cursor.return_value = corner + (QPoint(0, 8) if edge in ('left', 'right') else QPoint(-8, 0))
                    tab.check_edge_hover()
                    self.assertTrue(tab.isVisible(), edge)
                    cursor.return_value = tab.geometry().center()
                    tab.check_edge_hover()
                    self.assertTrue(panel.isVisible(), edge)

    def test_handle_leaves_reserved_dock_area_available(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QScreen
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch('window_navigator.QApplication.applicationState',
                                                   return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            area = panel.screen().availableGeometry()
            for edge, insets in (('bottom', (0, 0, 0, -60)), ('left', (60, 0, 0, 0)),
                                  ('right', (0, 0, -60, 0))):
                work = area.adjusted(*insets)
                with self.subTest(edge=edge), patch.object(QScreen, 'availableGeometry', return_value=work):
                    panel.show()
                    frame = panel.frameGeometry()
                    frame.moveCenter(work.center())
                    dock_point = work.center()
                    if edge == 'bottom':
                        frame.moveBottom(work.bottom())
                        dock_point.setY(work.bottom() + 25)
                    elif edge == 'left':
                        frame.moveLeft(work.left())
                        dock_point.setX(work.left() - 25)
                    else:
                        frame.moveRight(work.right())
                        dock_point.setX(work.right() + 25)
                    panel.move(frame.topLeft())
                    tab = panel._edge_tab
                    with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()):
                        tab.check_pointer()
                    self.assertEqual(tab.docked_edge, edge)
                    self.assertEqual(getattr(tab.geometry(), edge)(), getattr(work, edge)())
                    with patch('window_navigator.QCursor.pos', return_value=dock_point):
                        tab._last_pointer = work.center()
                        tab.check_edge_hover()
                    self.assertTrue(tab.isVisible())
                    with patch('window_navigator.QCursor.pos', return_value=tab.geometry().center()):
                        tab.check_edge_hover()
                    self.assertTrue(panel.isVisible())
                    with patch('window_navigator.QCursor.pos', return_value=dock_point), patch(
                            'window_navigator.time.monotonic', return_value=10.0) as now:
                        tab.check_pointer()
                        now.return_value += 0.13
                        tab.check_pointer()
                    self.assertTrue(tab.isVisible())
                    former_handle = tab.geometry().center()
                    tab.reveal()
                    # The Dock grows while the panel is expanded and covers
                    # the spot where the old handle was visible.
                    smaller_work = work.adjusted(*insets)
                    self.assertFalse(smaller_work.contains(former_handle))
                    with patch.object(QScreen, 'availableGeometry', return_value=smaller_work), patch(
                            'window_navigator.QCursor.pos', return_value=former_handle):
                        tab.check_pointer()
                        self.assertTrue(tab.isVisible())
                        self.assertEqual(getattr(tab.geometry(), edge)(), getattr(smaller_work, edge)())
                        tab.check_edge_hover()
                        self.assertFalse(panel.isVisible())
                    panel.screen().availableGeometryChanged.emit(work)
                    self.assertEqual(getattr(tab.geometry(), edge)(), getattr(work, edge)())
                    with patch('window_navigator.QCursor.pos', return_value=tab.geometry().center()):
                        tab.check_edge_hover()
                    self.assertTrue(panel.isVisible())
            panel.close()

    def test_stage_manager_inset_preserves_left_edge_until_dragged_away(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtGui import QMoveEvent
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            area = panel.screen().availableGeometry()
            start = area.topLeft() + QPoint(0, 60)
            panel.move(start)
            tab = panel._edge_tab
            with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()):
                tab.check_pointer()
            for _ in range(2):
                self.assertTrue(tab.isVisible())
                self.assertEqual(tab.geometry().left(), area.left())
                tab.reveal()
                with patch.object(QMoveEvent, 'spontaneous', return_value=True), patch(
                        'window_navigator.QApplication.platformName', return_value='cocoa'):
                    panel.move(start + QPoint(180, 0))  # Asynchronous window manager move.
                self.assertTrue(tab.timer.isActive())
                with patch('window_navigator.QCursor.pos', return_value=panel.frameGeometry().center()):
                    tab.check_pointer()
                self.assertTrue(panel.isVisible())
                near_handle = QPoint(tab.geometry().right() + 3, tab.geometry().center().y())
                with patch('window_navigator.QCursor.pos', return_value=near_handle):
                    tab.check_pointer()
                self.assertTrue(panel.isVisible())  # The hover target stays open after the inset.
                with patch('window_navigator.QCursor.pos', return_value=start + QPoint(90, 80)):
                    tab.check_pointer()  # Pointer in the gap between the handle and the inset panel.
            tab.reveal()
            with patch.object(QMoveEvent, 'spontaneous', return_value=True), patch(
                    'window_navigator.QApplication.mouseButtons', return_value=Qt.MouseButton.LeftButton):
                panel.move(area.topLeft() + QPoint((area.width() - panel.frameGeometry().width()) // 2,
                                                      (area.height() - panel.frameGeometry().height()) // 2))
            self.assertIsNone(tab.edge())
            panel.close()

    def test_compositor_move_without_mouse_buttons_detaches_revealed_panel(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QMoveEvent
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch('window_navigator.QApplication.applicationState',
                                                   return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            tab = panel._edge_tab
            screen = panel.screen()
            area = screen.availableGeometry()
            with patch('window_navigator.QCursor.pos', return_value=area.bottomRight()):
                for edge in ('top', 'right', 'bottom', 'left'):
                    tab.stow(screen, edge, panel.frameGeometry())
                    tab.reveal()
                    tab._set_drop_target(edge)
                    frame = panel.frameGeometry()
                    frame.moveCenter(area.center())
                    with patch.object(QMoveEvent, 'spontaneous', return_value=True), patch(
                            'window_navigator.QApplication.platformName', return_value='xcb'), patch.object(
                            tab, '_native_mouse_buttons', None), patch(
                            'window_navigator.QApplication.mouseButtons', return_value=Qt.MouseButton.NoButton):
                        panel.move(frame.topLeft())
                    tab.check_pointer()
                    self.assertTrue(panel.isVisible(), edge)
                    self.assertEqual(panel.pos(), frame.topLeft())
                    self.assertFalse(tab.timer.isActive())
                    self.assertIsNone(tab._drag_dock)
            panel.close()

    def test_first_title_bar_drag_counts_as_a_visit_for_auto_hide(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QMoveEvent
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show_floating()
            area = panel.screen().availableGeometry()
            with patch('window_navigator.QCursor.pos', return_value=area.bottomLeft()):
                right_x = area.right() - panel.frameGeometry().width() + 1
                with patch.object(QMoveEvent, 'spontaneous', return_value=True), patch(
                        'window_navigator.QApplication.mouseButtons', return_value=Qt.MouseButton.LeftButton):
                    panel.move(right_x, area.top() + 80)
                panel._edge_tab.finish_title_drag()
                panel._edge_tab.check_pointer()
                self.assertEqual(panel._edge_tab.docked_edge, 'right')
                self.assertTrue(panel._edge_tab.isVisible())
            panel.close()

    def test_edge_drop_hides_before_alignment_and_waits_for_new_hover(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QEvent, QPoint, Qt
        from PyQt6.QtWidgets import QApplication
        from window_navigator import WindowNavigatorPanel

        with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
                'app_config.update_config'), patch.object(QApplication, 'applicationState',
                                                         return_value=Qt.ApplicationState.ApplicationActive):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            panel.show()
            tab = panel._edge_tab
            area = panel.screen().availableGeometry()
            # Leave room below the panel to approach the handle on small logical screens.
            panel.resize(panel.width(), min(panel.height(), area.height() // 2))
            panel.move(area.right() - panel.width() // 2, area.top() + 10)
            tab._drag_dock = (panel.screen(), tab.edge(), panel.frameGeometry())
            release = QPoint(area.right(), panel.frameGeometry().bottom() - 10)
            moves_while_visible = []
            move = panel.move

            def record_move(*args):
                moves_while_visible.append(panel.isVisible())
                move(*args)

            with patch.object(tab, 'mouse_buttons_down', return_value=0), patch.object(
                    panel, 'move', side_effect=record_move), patch('window_navigator.QCursor.pos', return_value=release):
                QApplication.sendEvent(panel, QEvent(QEvent.Type.NonClientAreaMouseButtonRelease))
                self.assertEqual(moves_while_visible, [False])
                self.assertEqual(tab.docked_edge, 'right')
                self.assertTrue(tab.geometry().contains(release))
                tab._hover_reveal(release)  # Enter caused by showing the tab under the mouse.
                tab.check_edge_hover()
                self.assertFalse(panel.isVisible())
            with patch('window_navigator.QCursor.pos', return_value=area.center()):
                tab.check_edge_hover()
            with patch('window_navigator.QCursor.pos', return_value=release):
                tab.check_edge_hover()
            self.assertTrue(panel.isVisible())
            self.assertEqual(panel.frameGeometry().right(), area.right())
            with patch('window_navigator.QCursor.pos', return_value=release):
                tab.stow(panel.screen(), 'right', panel.frameGeometry())
                tab.check_edge_hover()
                self.assertTrue(tab.isVisible())
            with patch('window_navigator.QCursor.pos', return_value=release + QPoint(0, 1)):
                tab.check_edge_hover()
            self.assertTrue(panel.isVisible())
            with patch('window_navigator.QCursor.pos', return_value=release):
                tab.stow(panel.screen(), 'right', panel.frameGeometry())
            # Approach below the icon, beyond the end of the original panel.
            below = QPoint(area.right() - 20, tab.geometry().bottom() + 64)
            self.assertTrue(area.contains(below))
            self.assertFalse(panel.frameGeometry().contains(below))
            with patch('window_navigator.QCursor.pos', return_value=below):
                tab.check_edge_hover()
            self.assertFalse(panel.isVisible())
            panel.close()

    def test_horizontal_edge_guide_and_handle_follow_off_center_frame(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        with patch('app_config.update_config'), patch(
                'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
            panel.show()
            tab = panel._edge_tab
            area = panel.screen().availableGeometry()
            for edge in ('top', 'bottom'):
                for fraction in (1, 3):
                    frame = panel.frameGeometry()
                    frame.moveLeft(area.left() + (area.width() - frame.width()) * fraction // 4)
                    if edge == 'top':
                        frame.moveTop(area.top())
                    else:
                        frame.moveBottom(area.bottom())
                    panel.move(frame.topLeft())
                    tab._set_drop_target(edge)
                    guide = tab._edge_guide.geometry()
                    self.assertEqual((guide.left(), guide.width()), (frame.left(), frame.width()))
                    with patch.object(tab, 'mouse_buttons_down', return_value=0), patch(
                            'window_navigator.QCursor.pos', return_value=frame.topLeft()):
                        self.assertTrue(tab.stow_dropped_panel())
                    self.assertLessEqual(abs(tab.geometry().center().x() - frame.center().x()), 1)
                    tab.reveal()
                    self.assertEqual(panel.frameGeometry().left(), frame.left())
            panel.close()

    def test_stowed_handle_tracks_rebased_display_and_survives_transient_clamping(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QObject, QPoint, QRect, pyqtSignal
        from window_navigator import WindowNavigatorPanel

        class Display(QObject):
            geometryChanged = pyqtSignal(QRect)
            availableGeometryChanged = pyqtSignal(QRect)

            def geometry(self):
                return self.area

            availableGeometry = geometry

        screen = Display()
        home = QRect(0, 0, 1600, 1000)
        with patch('app_config.read_config', return_value={}), patch('app_config.update_config'), \
                patch('window_navigator.QApplication.screens', return_value=[screen]):
            panel = WindowNavigatorPanel()
            self.addCleanup(panel.deleteLater)
            tab = panel._edge_tab
            # This synthetic display includes (0, 0), which may belong to
            # the host menu bar. Do not map it onto a real desktop.
            show = patch.object(tab, '_show_at_edge')
            show.start()
            self.addCleanup(show.stop)
            panel.resize(320, 400)
            for edge, dropped in (('right', False), ('right', True), ('left', True),
                                  ('top', True), ('bottom', True)):
                with self.subTest(edge=edge, dropped=dropped):
                    screen.area = home
                    frame = panel.frameGeometry()
                    frame.moveTopLeft(QPoint(480, 270))
                    with patch('window_navigator.QCursor.pos', return_value=QPoint(600, 380)):
                        tab.stow(screen, edge, frame, dropped=dropped)
                    original = tab.geometry()
                    side = edge in ('left', 'right')
                    for area in (home.translated(1800, 1200), QRect(-1200, -400, 1200, 750),
                                 QRect(0, 0, 300, 240), home):
                        screen.area = area
                        screen.geometryChanged.emit(area)
                        if area.size() == home.size():
                            self.assertEqual(tab.geometry(), original.translated(area.topLeft()))
                        screen.availableGeometryChanged.emit(area)
                        # The window manager can move the hidden tool independently.
                        panel.move(area.topLeft())
                        tab._settle_screen()
                        self.assertEqual(getattr(tab.geometry(), edge)(), getattr(area, edge)())
                        if area.size() == home.size():
                            self.assertEqual(tab.geometry(), original.translated(area.topLeft()))
                        elif area.width() == 1200:
                            center = tab.geometry().translated(-area.topLeft()).center()
                            before = original.center()
                            axis = QPoint.y if side else QPoint.x
                            self.assertAlmostEqual(axis(center), axis(before) * 0.75, delta=1)
                        self.assertTrue(area.contains(tab.geometry()))
                    tab.dismiss()

    def test_startup_respects_auto_hide_and_current_geometry(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        area = self.app.primaryScreen().availableGeometry()
        for enabled, at_edge in ((False, True), (True, False), (True, True)):
            x = area.left() if at_edge else area.center().x() - 110
            config = {'navigator_geometry': [x, area.center().y() - 80, 220, 160],
                      'navigator_dock_edge': 'left', 'navigator_edge_auto_hide': enabled}
            with self.subTest(enabled=enabled, at_edge=at_edge), patch(
                    'app_config.read_config', return_value=config), patch('app_config.update_config'), patch(
                    'window_navigator.QApplication.applicationState',
                    return_value=Qt.ApplicationState.ApplicationInactive) as state:
                panel = WindowNavigatorPanel()
                self.addCleanup(panel.deleteLater)
                tab = panel._edge_tab
                panel.show_floating(restore_position=True)
                self.assertFalse(panel.isVisible())
                self.assertFalse(tab.isVisible())
                state.return_value = Qt.ApplicationState.ApplicationActive
                panel._sync_floating_visibility(state.return_value)
                stowed = enabled and at_edge and tab.supports_edge_docking
                self.assertEqual(tab.isVisible(), stowed)
                self.assertEqual(panel.isVisible(), not stowed)
                self.assertTrue(panel.navigator_visible())
                panel.close()

    def test_side_handle_height_survives_restart(self):
        import json
        from unittest.mock import patch
        from PyQt6.QtCore import QPoint, Qt
        from window_navigator import WindowNavigatorPanel

        for edge in ('left', 'right'):
            config = {}
            with self.subTest(edge=edge), patch('app_config.read_config', return_value=config), patch(
                    'app_config.update_config', side_effect=lambda values, **_: config.update(values)), patch(
                    'window_navigator.QApplication.applicationState', return_value=Qt.ApplicationState.ApplicationActive):
                panel = WindowNavigatorPanel()
                self.addCleanup(panel.deleteLater)
                panel.resize(340, 360)
                panel.show()
                area = panel.screen().availableGeometry()
                frame = panel.frameGeometry()
                frame.moveTop(area.top() + 60)
                if edge == 'left':
                    frame.moveLeft(area.left())
                else:
                    frame.moveRight(area.right())
                panel.move(frame.topLeft())
                release = QPoint(getattr(area, edge)(), frame.top() + 90)
                with patch('window_navigator.QCursor.pos', return_value=release):
                    panel._edge_tab.stow(panel.screen(), edge, frame, dropped=True)
                original = panel._edge_tab.geometry()
                # At 200% scaling the requested frame can extend beyond the work area.
                top = max(area.top(), min(frame.top(), area.bottom() + 1 - frame.height()))
                self.assertEqual(panel.frameGeometry().top(), top)
                panel.close()
                config.update(json.loads(json.dumps(config)))
                for legacy in (False, True):
                    if legacy:
                        # A pre-profile settings file cannot retain a newer
                        # per-display anchor after losing the old offset.
                        for field in ('navigator_side_handle', 'navigator_display_positions', 'navigator_stowed_display'):
                            config.pop(field, None)
                    restored = WindowNavigatorPanel()
                    self.addCleanup(restored.deleteLater)
                    restored.show_floating(restore_position=True)
                    tab = restored._edge_tab
                    self.assertFalse(restored.isVisible())
                    self.assertTrue(tab.isVisible())
                    self.assertEqual(tab.docked_edge, edge)
                    self.assertEqual(tab.y(), top if legacy else original.top())
                    tab.reveal()
                    self.assertEqual(restored.frameGeometry().top(), top)
                    restored.close()

    def test_restart_preserves_dropped_edge_in_all_corners(self):
        from unittest.mock import patch
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel, _navigator_work_area

        for vertical in ('top', 'bottom'):
            for side in ('left', 'right'):
                for edge in (side, vertical):
                    config = {}
                    with self.subTest(vertical=vertical, side=side, edge=edge), patch(
                            'app_config.read_config', return_value=config), patch(
                            'app_config.update_config', side_effect=lambda values, **_: config.update(values)), patch(
                            'window_navigator.QApplication.applicationState',
                            return_value=Qt.ApplicationState.ApplicationActive):
                        panel = WindowNavigatorPanel()
                        self.addCleanup(panel.deleteLater)
                        panel.resize(340, 300)
                        panel.show()
                        area = _navigator_work_area(panel.screen())
                        frame = panel.frameGeometry()
                        getattr(frame, 'move' + side.title())(getattr(area, side)())
                        getattr(frame, 'move' + vertical.title())(getattr(area, vertical)())
                        panel.move(frame.topLeft())
                        with patch('window_navigator.QCursor.pos', return_value=frame.center()):
                            panel._edge_tab.stow(panel.screen(), edge, frame, dropped=True)
                        original = panel._edge_tab.geometry()
                        panel.close()
                        restored = WindowNavigatorPanel()
                        self.addCleanup(restored.deleteLater)
                        restored.show_floating(restore_position=True)
                        tab = restored._edge_tab
                        try:
                            self.assertFalse(restored.isVisible())
                            self.assertTrue(tab.isVisible())
                            self.assertEqual(tab.docked_edge, edge)
                            self.assertEqual(tab.geometry(), original)
                        finally:
                            restored.close()

    def test_corner_drop_centers_handle_on_panel_and_preserves_side_drop_height(self):
        from unittest.mock import patch
        from window_navigator import WindowNavigatorPanel

        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        tab = panel._edge_tab
        with patch('app_config.update_config'):
            for edge in ('bottom', 'right', 'top', 'left'):
                with self.subTest(edge=edge):
                    panel.show()
                    area = panel.screen().availableGeometry()
                    release = area.bottomRight() if edge in ('bottom', 'right') else area.topLeft()
                    frame = panel.frameGeometry()
                    frame.moveCenter(release)
                    with patch('window_navigator.QCursor.pos', return_value=release):
                        tab.stow(panel.screen(), edge, frame, dropped=True)
                    self.assertTrue(area.contains(tab.geometry()))
                    if edge in ('top', 'bottom'):
                        expected_left = area.left() if edge == 'top' else area.right() - frame.width() + 1
                        self.assertEqual(panel.pos().x(), expected_left)
                        self.assertLessEqual(abs(tab.geometry().center().x() - panel.frameGeometry().center().x()), 1)
                    elif self.app.platformName() in ('xcb', 'windows'):
                        # These platforms align the handle with the panel title.
                        self.assertEqual(tab.y(), panel.frameGeometry().top())
                        self.assertEqual(getattr(tab.geometry(), edge)(), getattr(area, edge)())
                    else:
                        self.assertTrue(tab.geometry().contains(release))
                    docked = tab.geometry()
                    # Moving the pointer away must not move the handle on a work-area update.
                    with patch('window_navigator.QCursor.pos', return_value=area.center()):
                        tab.place_on_edge(area)
                    self.assertEqual(tab.geometry(), docked)
                    tab.reveal()
                    if edge in ('top', 'bottom'):
                        self.assertLessEqual(abs(panel.frameGeometry().center().x() - tab.geometry().center().x()), 1)
                        panel.resize(panel.width() + 29, panel.height())
                        tab.stow(panel.screen(), edge, panel.frameGeometry())
                        tab.reveal()
                        self.assertLessEqual(abs(panel.frameGeometry().center().x() - tab.geometry().center().x()), 1)
            panel.close()

    def test_title_drag_restores_drop_geometry_and_original_resize_limits(self):
        for auto_hide in (False, True):
            with self.subTest(auto_hide=auto_hide):
                self._check_title_drag(auto_hide)

    def _check_title_drag(self, auto_hide):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from window_navigator import WindowNavigatorPanel

        from PyQt6.QtCore import Qt
        active_state = patch('window_navigator.QApplication.applicationState',
                             return_value=Qt.ApplicationState.ApplicationActive)
        active_state.start()
        self.addCleanup(active_state.stop)
        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        panel.show()
        panel.setGeometry(20, 80, 280, 320)
        tab = panel._edge_tab
        tab.auto_hide = auto_hide
        buttons = Mock(return_value=1)
        native = Mock()
        native.contentMinSize.return_value = (200, 150)
        native.contentMaxSize.return_value = (1000, 800)
        content_size = SimpleNamespace(width=280, height=320)
        native.contentRectForFrameRect_.return_value.size = content_size
        native.frame.return_value.size = SimpleNamespace(width=280, height=340)
        native.styleMask.return_value = 15
        native.standardWindowButton_.return_value = None
        bridge = Mock()
        bridge.objc_object.return_value.window.return_value = native
        appkit = Mock(NSWindowStyleMaskResizable=8, NSEventMaskLeftMouseDown=2,
                      NSEventMaskLeftMouseUp=4, NSEventMaskLeftMouseDragged=64,
                      NSEventTypeLeftMouseDown=1, NSEventTypeLeftMouseUp=2, NSEventModifierFlagControl=1 << 18)
        native.contentView.return_value.convertPoint_fromView_.side_effect = (
            lambda point, view: SimpleNamespace(x=point.x, y=content_size.height - point.y))
        press = Mock()
        press.type.return_value = appkit.NSEventTypeLeftMouseDown
        press.modifierFlags.return_value = 0
        press.window.return_value = native
        press.clickCount.return_value = 1
        # A real Cocoa panel installs its monitor when shown, before the mock.
        tab.stop_title_press_monitor()
        with patch.dict('sys.modules', objc=bridge, AppKit=appkit), patch.object(tab, '_native_mouse_buttons', buttons):
            tab.start_title_press_monitor()
            _, on_press = appkit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_.call_args.args
            native.inLiveResize.return_value = True
            tab.guard_title_drag()
            native.setContentMaxSize_.assert_not_called()
            native.inLiveResize.return_value = False
            for x, y in ((1, 200), (0, 330), (100, 339)):
                press.locationInWindow.return_value = SimpleNamespace(x=x, y=y)
                self.assertIs(on_press(press), press)
            press.locationInWindow.return_value = SimpleNamespace(x=130, y=330)
            press.clickCount.return_value = 2
            self.assertIs(on_press(press), press)
            press.clickCount.return_value = 1
            native.standardWindowButton_.return_value = Mock()  # A title-bar control handled the hit.
            self.assertIs(on_press(press), press)
            native.setStyleMask_.assert_not_called()
            native.standardWindowButton_.return_value = None
            with patch.object(tab, 'edge', return_value='right'):
                self.assertIs(on_press(press), press)
                self.assertIsNone(tab._drag_dock)
            native.setStyleMask_.assert_called_once_with(7)
            native.setContentMinSize_.assert_called_once_with(content_size)
            native.setContentMaxSize_.assert_called_once_with(content_size)
            area = panel.screen().availableGeometry()
            panel.move(area.right() - panel.frameGeometry().width() + 1,
                       area.center().y() - panel.frameGeometry().height() // 2)
            tab.guard_title_drag()
            guide = tab._edge_guide
            self.assertEqual(guide.isVisible(), auto_hide)
            if auto_hide:
                self.assertEqual(guide.geometry().right(), area.right())
                self.assertEqual(guide.width(), 5)
                self.assertEqual(guide.height(), panel.frameGeometry().height())
                self.assertEqual(guide.grab().toImage().pixelColor(2, 10).name(), '#378bff')
            panel.move(40, 65)
            tab.guard_title_drag()
            self.assertFalse(guide.isVisible())
            drop = panel.geometry()
            tab._check_drag_release()
            self.assertTrue(tab._drag_settled.isActive())
            buttons.return_value = 0
            tab._check_drag_release()
            panel.setGeometry(0, 0, 500, 500)  # Late placement from a window manager.
            native.styleMask.return_value = 7
            tab._check_drag_release()
            native.setStyleMask_.assert_called_with(15)
            self.assertEqual(panel.geometry(), drop)
            native.setContentMinSize_.assert_called_with((200, 150))
            native.setContentMaxSize_.assert_called_with((1000, 800))
            self.assertFalse(tab._drag_settled.isActive())
            panel.hide()
            appkit.NSEvent.removeMonitor_.assert_called_once()

    def test_maximize_menu_ignores_filter_and_only_targets_open_main_windows(self):
        from unittest.mock import patch
        from PyQt6.QtCore import QEvent
        from PyQt6.QtGui import QCloseEvent
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QMenu
        import main_window
        from i18n import t

        normal, minimized, fullscreen, closing, hidden = windows = [
            main_window.MainWindow() for _ in range(5)]
        floating = main_window.WindowNavigatorPanel()
        try:
            normal.showNormal()
            minimized.showMinimized()
            fullscreen.showFullScreen()
            closing.showNormal()
            closing._closing_in_progress = True
            # Earlier tests can save "open maximized" as the startup state.
            hidden.hide()
            floating.show()
            if self.app.platformName() == "cocoa":
                QTest.qWait(1000)  # Allow the native fullscreen Space transition to settle.

            def select_maximize(menu, *_):
                refresh, separator, maximize = menu.actions()[-3:]
                self.assertEqual(refresh.text(), t("window.refresh"))
                self.assertTrue(separator.isSeparator())
                self.assertEqual(maximize.text(), t("window.maximize_all"))
                self.assertFalse(maximize.isCheckable())
                maximize.trigger()

            for panel in (normal.nav_panel, floating):
                normal.showNormal()
                minimized.showMinimized()
                if self.app.platformName() == "cocoa":
                    QTest.qWait(600)  # macOS animates minimization asynchronously.
                panel.search_input.setText("no-matching-window")
                with patch.object(QMenu, "exec", select_maximize):
                    panel.settings_btn.click()
                self.assertFalse(normal.isMaximized())
                for _ in range(300):
                    QTest.qWait(10)
                    if normal.isMaximized() and minimized.isMaximized() and not minimized.isMinimized():
                        break
                self.assertTrue(normal.isMaximized())
                if self.app.platformName() == "cocoa":
                    # Qt can briefly report maximized while the Dock still owns the window.
                    native = minimized._native_ns_window()
                    self.assertFalse(native.isMiniaturized())
                    self.assertTrue(native.isZoomed())
                self.assertTrue(minimized.isMaximized())
                self.assertFalse(minimized.isMinimized())
                self.assertTrue(fullscreen.isFullScreen())
                self.assertFalse(closing.isMaximized())
                self.assertFalse(hidden.isVisible())
                self.assertFalse(floating.isMaximized())
        finally:
            closing._closing_in_progress = False
            floating.deleteLater()
            for window in windows:
                window._force_closing = True
                # Qt can skip closeEvent for a never-shown window. It still
                # owns the Git workers restored with the sidebar preference.
                self.app.sendEvent(window, QCloseEvent())
                window.deleteLater()
            for _ in range(5):
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    def test_destroying_panel_stops_independent_edge_handle_timers(self):
        from PyQt6 import sip
        from window_navigator import WindowNavigatorPanel

        panel = WindowNavigatorPanel()
        tab = panel._edge_tab
        for timer in (tab.timer, tab.hover_timer, tab._drag_settled):
            timer.start(50)
        sip.delete(panel)
        self.assertFalse(any(t.isActive() for t in (tab.timer, tab.hover_timer, tab._drag_settled)))

    def test_window_name_size_menu_syncs_and_restores_only_list_font(self):
        from unittest.mock import patch
        from PyQt6.QtWidgets import QMenu
        import app_config
        from main_window import MainWindow, WindowNavigatorPanel
        from i18n import t

        panel = WindowNavigatorPanel()
        embedded = WindowNavigatorPanel(embedded=True)
        self.addCleanup(panel.deleteLater)
        self.addCleanup(embedded.deleteLater)
        config = {}
        def save(values, **kwargs):
            config.update(values)
            return True
        def choose(menu, *args):
            submenu = next(a.menu() for a in menu.actions() if a.text() == t("window.switch_font_size"))
            actions = {a.data(): a for a in submenu.actions()}
            actions[20].trigger()
        with patch.object(QMenu, 'exec', choose), patch.object(app_config, 'update_config', save), \
                patch.object(app_config, 'read_config', return_value=config), \
                patch.object(MainWindow, '_iter_navigators', return_value=[panel, embedded]):
            panel._show_settings_menu()
            fresh = WindowNavigatorPanel()
            self.addCleanup(fresh.deleteLater)
            for nav in (embedded, panel, fresh):
                nav.apply_gui_font_scale(1.5)
                nav.window_list.ensurePolished()
                self.assertEqual(nav.window_list.font().pointSize(), 20)
            self.assertEqual(config, {'navigator_list_font_pt': 20})
            embedded._set_list_font_size(0)
            self.assertEqual(panel.window_list.font().pixelSize(), panel._sf(max(panel._font_size, 14) + 2))

    def test_disposing_navigator_while_settings_menu_is_open(self):
        from PyQt6 import sip
        from PyQt6.QtCore import QTimer
        from main_window import WindowNavigatorPanel
        panel = WindowNavigatorPanel()
        panel.show()
        self.app.processEvents()
        QTimer.singleShot(0, panel.deleteLater)
        panel._show_settings_menu()
        self.assertTrue(sip.isdeleted(panel))

    def test_refresh_after_last_window_disappears_clears_navigator(self):
        from unittest.mock import patch
        from main_window import MainWindow

        host = MainWindow()
        self.addCleanup(host.deleteLater)
        self.addCleanup(host.close)
        panel = host.nav_panel
        with patch.object(MainWindow, '_iter_navigators', return_value=[panel]), \
                patch.object(panel, '_visible_main_windows',
                             side_effect=lambda app: [host] if host.isVisible() else []):
            for refresh in (lambda: panel._apply_compact_mode(not panel._compact_mode),
                            lambda: MainWindow._broadcast_navigator_refresh(invalidate_cache=True)):
                host.show()
                panel._force_refresh()
                self.assertEqual(panel.window_list.count(), 1)
                host.hide()
                refresh()
                self.assertEqual(panel.window_list.count(), 0)
                self.assertEqual(panel._window_refs, {})

    def test_title_change_refreshes_without_polling(self):
        """标题变化经 windowTitleChanged 信号即时刷新列表（不等 30 秒兜底轮询）；
        重复刷新不重复挂钩。"""
        import main_window
        from window_navigator import WindowNavigatorPanel
        w = None
        nav = None
        try:
            w = main_window.MainWindow()
            w.setWindowTitle('NAV_EVT_BEFORE')
            w.show()
            self.app.processEvents()

            nav = WindowNavigatorPanel()
            nav._compact_mode = False   # 显示原始标题，便于断言（默认提取文件夹名）
            nav._refresh_window_list()
            hooked = len(nav._hooked_windows)
            self.assertGreaterEqual(hooked, 1)
            nav._refresh_window_list()   # 再刷一次不应重复挂钩
            self.assertEqual(len(nav._hooked_windows), hooked)

            w.setWindowTitle('NAV_EVT_AFTER')
            self.app.processEvents()
            titles = [nav.window_list.item(i).text()
                      for i in range(nav.window_list.count())]
            self.assertTrue(any('NAV_EVT_AFTER' in t for t in titles), titles)
        finally:
            from PyQt6.QtCore import QEvent
            if nav is not None:
                nav.deleteLater()
            if w is not None:
                w.close()
                w.deleteLater()
            for _ in range(5):
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    def test_embedded_highlight_pinned_to_owner(self):
        """内嵌导航列表的高亮永远标识宿主窗口自己，不跟随全局活动窗口。

        回归：此前窗口激活时 changeEvent 把活动窗口 select_window 广播给所有
        面板，导致每个窗口内嵌列表都高亮「别的窗口」——在自己窗口里高亮别人
        没有意义。浮动面板（无钉死）保持跟随活动窗口的原行为。
        """
        import main_window
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        def current_wid(nav):
            item = nav.window_list.currentItem()
            return item.data(Qt.ItemDataRole.UserRole) if item else None

        windows = []
        floating = None
        try:
            for title in ('PIN_T1', 'PIN_T2'):
                w = main_window.MainWindow()
                w.setWindowTitle(title)
                w.show()
                windows.append(w)
            self.app.processEvents()
            a, b = windows

            for w in (a, b):
                w.nav_panel._force_refresh()
            self.assertEqual(current_wid(a.nav_panel), id(a),
                             "A 的内嵌列表应高亮 A 自己")
            self.assertEqual(current_wid(b.nav_panel), id(b),
                             "B 的内嵌列表应高亮 B 自己")

            # 模拟窗口激活广播（changeEvent 对所有面板 select_window(active)）
            for w in (a, b):
                w.nav_panel.select_window(b)
            self.assertEqual(current_wid(a.nav_panel), id(a),
                             "B 激活后 A 的内嵌列表仍应高亮 A 自己")
            self.assertEqual(current_wid(b.nav_panel), id(b))

            # 刷新重建后钉住不丢
            a.nav_panel._force_refresh()
            self.assertEqual(current_wid(a.nav_panel), id(a))

            # 浮动面板（无钉死）保持跟随活动窗口
            floating = WindowNavigatorPanel()
            floating._refresh_window_list()
            floating.select_window(b)
            self.assertEqual(current_wid(floating), id(b),
                             "浮动面板应跟随被激活的窗口")
        finally:
            from PyQt6.QtCore import QEvent
            if floating is not None:
                floating.deleteLater()
            for w in windows:
                w.close()
                w.deleteLater()
            for _ in range(5):
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    def test_embedded_list_filters_to_own_screen(self):
        """多显示器：钉死的内嵌列表只显示与宿主同屏的窗口（编号保持全局
        稳定）；浮动面板不过滤，保留跨屏跳转入口；窗口挪屏后列表跟着变。"""
        import main_window
        from PyQt6.QtCore import Qt
        from window_navigator import WindowNavigatorPanel

        def listed_ids(nav):
            return {nav.window_list.item(i).data(Qt.ItemDataRole.UserRole)
                    for i in range(nav.window_list.count())}

        windows = []
        floating = None
        try:
            for title in ('SCR_T1', 'SCR_T2'):
                w = main_window.MainWindow()
                w.setWindowTitle(title)
                w.show()
                windows.append(w)
            self.app.processEvents()
            a, b = windows
            a._screen_key = lambda: 'screen-1'
            b._screen_key = lambda: 'screen-2'

            a.nav_panel._force_refresh()
            b.nav_panel._force_refresh()
            self.assertEqual(listed_ids(a.nav_panel), {id(a)},
                             "A 的内嵌列表只应显示同屏（screen-1）的窗口")
            self.assertEqual(listed_ids(b.nav_panel), {id(b)},
                             "B 的内嵌列表只应显示同屏（screen-2）的窗口")
            # 编号保持全局稳定：B 全局序号为 2，即使本屏只有它一个
            self.assertTrue(
                b.nav_panel.window_list.item(0).text().startswith('2.'),
                f"B 应保留全局序号 2: {b.nav_panel.window_list.item(0).text()}")

            # 浮动面板不过滤（跨屏跳转入口）
            floating = WindowNavigatorPanel()
            floating._refresh_window_list()
            self.assertTrue({id(a), id(b)}.issubset(listed_ids(floating)),
                            "浮动面板应列出所有屏幕的窗口")

            # B 挪回 screen-1 → A 的列表出现 B
            b._screen_key = lambda: 'screen-1'
            a.nav_panel._force_refresh()
            self.assertEqual(listed_ids(a.nav_panel), {id(a), id(b)},
                             "窗口挪屏后同屏列表应把它收进来")
        finally:
            from PyQt6.QtCore import QEvent
            if floating is not None:
                floating.deleteLater()
            for w in windows:
                w.close()
                w.deleteLater()
            for _ in range(5):
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    def test_cross_screen_move_broadcasts_refresh(self):
        """窗口被拖到另一块显示器（screen key 变化）时应立即广播刷新，
        不等 30 秒兜底轮询。"""
        import main_window
        from unittest import mock
        w = None
        try:
            w = main_window.MainWindow()
            w.show()
            self.app.processEvents()
            # 先动一次，确保 _nav_screen_key_seen 已初始化（首次落位不广播）
            w.move(w.x() + 5, w.y())
            self.app.processEvents()
            with mock.patch.object(main_window.MainWindow,
                                   '_broadcast_navigator_refresh') as m:
                w._screen_key = lambda: 'another-display'
                w.move(w.x() + 7, w.y())
                self.app.processEvents()
                m.assert_called()
        finally:
            from PyQt6.QtCore import QEvent
            if w is not None:
                w.close()
                w.deleteLater()
            for _ in range(5):
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()

    def test_dock_mode_static_roundtrip(self):
        import main_window
        MW = main_window.MainWindow
        before = MW._navigator_dock_mode
        try:
            MW._set_navigator_dock_mode('embed')
            self.assertEqual(MW._navigator_dock_mode, 'embed')
            MW._set_navigator_dock_mode('float')
            self.assertEqual(MW._navigator_dock_mode, 'float')
        finally:
            MW._set_navigator_dock_mode(before)

    def test_broadcast_refresh_does_not_raise(self):
        # 走 main_window.MainWindow._iter_navigators 的延迟引用路径
        import main_window
        main_window.MainWindow._broadcast_navigator_refresh()

    def test_nav_font_not_double_scaled_after_theme_reapply(self):
        """换主题后内嵌导航字号保持 GUI Font 单次缩放，不被二次放大。

        回归：_apply_theme 会还原并清空 _scale_gui_font_sizes 的基准缓存，随后
        nav_panel.apply_theme 写入的是「已按 GUI Font 缩放」的样式；若缩放遍历
        不排除导航面板，会把 16px 误当基准再乘比例 → 19px，且只发生在换过主题
        的窗口上，各窗口导航字号漂移不一致。"""
        import re as _re
        import main_window
        w = None
        try:
            w = main_window.MainWindow()
            w.show()
            self.app.processEvents()

            w._gui_font_size = 14
            w._apply_gui_font()  # 下发 GUI Font 比例到导航面板
            expected = w.nav_panel._sf(16)  # 列表基准 16px（控制栏+2）× (14/12)

            def list_px():
                m = _re.search(r'font-size:\s*(\d+)px',
                               w.nav_panel.window_list.styleSheet())
                return int(m.group(1)) if m else None

            self.assertEqual(list_px(), expected)
            # 连续两次重应用主题：字号必须稳定在单次缩放值
            for _ in range(2):
                w._apply_theme(w.current_theme)
                self.assertEqual(list_px(), expected)
        finally:
            from PyQt6.QtCore import QEvent
            if w is not None:
                w.close()
                w.deleteLater()
            for _ in range(5):
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()


class TestAttentionDotVisibility(unittest.TestCase):
    """「执行完毕」绿点必须始终画在可视区内。

    回归守卫：绿点原本画在条目矩形右端；窄侧栏下长窗口名会撑出横向滚动条，
    条目右端跑到可视区外，绿点整个不可见。修复后绿点右端被钳制到可视区右缘。
    """

    LONG_TITLE = "9. zhiyuan_linux_pinyin_input_methods_long_name"

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _green_pixels(self, list_width: int):
        """构造指定宽度的列表并返回可视区内绿点像素数。"""
        import main_window  # noqa: F401  先加载，破 window_navigator 的循环 import
        from window_navigator import NoHighlightDelegate, NAV_ATTENTION_ROLE
        from PyQt6.QtWidgets import QListWidget, QListWidgetItem
        from PyQt6.QtGui import QColor

        lw = QListWidget()
        _use_windows_ui_font(self, lw)
        lw.setItemDelegate(NoHighlightDelegate(lw))
        lw.setStyleSheet(
            "QListWidget{background:#16213e;} QListWidget::item{padding:8px;}")
        it = QListWidgetItem(self.LONG_TITLE)
        it.setData(NAV_ATTENTION_ROLE, True)
        it.setForeground(QColor('#a855f7'))
        lw.addItem(it)
        lw.resize(list_width, 120)
        lw.show()
        self.app.processEvents()
        try:
            img = lw.viewport().grab().toImage()
            count = 0
            for y in range(img.height()):
                for x in range(img.width()):
                    c = img.pixelColor(x, y)
                    if (abs(c.red() - 0x2e) < 25 and abs(c.green() - 0xcc) < 25
                            and abs(c.blue() - 0x71) < 25):
                        count += 1
            hbar_out = lw.horizontalScrollBar().maximum() > 0
            return count, hbar_out
        finally:
            from PyQt6.QtCore import QEvent
            lw.close()
            lw.deleteLater()
            self.app.sendPostedEvents(lw, QEvent.Type.DeferredDelete)

    def test_dot_visible_in_narrow_list(self):
        # 220px 窄列表：文字被截断、出横向滚动条，绿点仍须可见
        count, hbar_out = self._green_pixels(220)
        self.assertTrue(hbar_out, "前置条件不成立：窄列表未出横向滚动条")
        self.assertGreater(count, 0, "窄侧栏下「执行完毕」绿点画到了可视区外")

    def test_dot_visible_in_wide_list(self):
        # 宽列表：原有行为（画在条目右端附近）不受钳制影响
        count, hbar_out = self._green_pixels(500)
        self.assertFalse(hbar_out)
        self.assertGreater(count, 0)


if __name__ == '__main__':
    unittest.main()
