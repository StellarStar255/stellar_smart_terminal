"""Exercise drag feedback and final layout without user profiles."""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6 import sip
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QCursor
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

import drag_feedback
from widgets import TabDragPreview


class LayoutDragTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        from main_window import MainWindow
        cls.window = MainWindow

    @staticmethod
    def double_click(widget):
        # mouseDClick leaves the second press held, blocking deferred theme
        # changes and hover events in later tests that share QApplication.
        QTest.mouseDClick(widget, Qt.MouseButton.LeftButton)
        QTest.mouseRelease(widget, Qt.MouseButton.LeftButton)

    def wait_for_cleanup(self, done):
        from time import monotonic
        deadline = monotonic() + 3
        while not done() and monotonic() < deadline:
            QTest.qWait(20)
        self.assertTrue(done(), 'Qt did not finish deferred cleanup')

    def stop_live_pane(self, pane):
        # ConPTY runs in a separate owner. stop_process requests shutdown,
        # but Windows keeps its working directory locked until the child exits.
        from session_host import ManagedBackend, credential
        backend = pane._backend
        pane.stop_process()
        if isinstance(backend, ManagedBackend):
            key = credential(backend.sid)
            self.wait_for_cleanup(lambda: not key.exists())

    def new_window(self):
        win = self.window()
        win.resize(1200, 850)
        win.show()
        self.app.processEvents()

        def cleanup():
            if not sip.isdeleted(win):
                win._force_closing = True
                win.close()
                win.deleteLater()
            self.app.processEvents()
        self.addCleanup(cleanup)
        return win

    def test_escape_restores_page_and_hidden_tab_has_thumbnail(self):
        win = self.new_window()
        idx = win._add_new_tab(tab_name="Library")
        win.tab_widget.setCurrentIndex(0)
        original = win.tab_widget.currentWidget()
        pos = win._tab_page_rect().topLeft() + QPoint(12, 55)
        with patch.object(QApplication, 'topLevelAt', return_value=win), \
                patch.object(QCursor, 'pos', return_value=pos), \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton):
            win._begin_tab_drag(idx, pos)
            win._tab_drag_timer.timeout.emit()
            card = next(c for c in self.app.topLevelWidgets() if isinstance(c, TabDragPreview)
                        and c.cancel_drag is not None)
            self.assertIsNotNone(card._thumb)
            self.assertTrue(win._tab_drop_hint._label)
            QTest.keyClick(win, Qt.Key.Key_Escape)
            self.assertFalse(win._tab_drag_timer.isActive())
            self.assertFalse(win._tab_drop_hint.isVisible())
            self.assertIs(win.tab_widget.currentWidget(), original)
            self.assertEqual(win.tab_widget.count(), 2)
        self.wait_for_cleanup(lambda: sip.isdeleted(card))

    def test_last_moment_release_over_toolbar_cancels(self):
        win = self.new_window()
        idx = win._add_new_tab(tab_name="Cedar")
        page = win.tab_widget.widget(idx)
        pos = win._tab_page_rect().topLeft() + QPoint(10, 50)
        with patch.object(QApplication, 'topLevelAt', return_value=win), \
                patch.object(QCursor, 'pos', return_value=pos) as cursor, \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton) as buttons:
            win._begin_tab_drag(idx, pos)
            win._tab_drag_timer.timeout.emit()
            self.assertTrue(win._tab_drop_hint.isVisible())
            cursor.return_value = win.mapToGlobal(QPoint(12, 12))
            buttons.return_value = Qt.MouseButton.NoButton
            win._tab_drag_timer.timeout.emit()
        self.assertEqual(win.tab_widget.indexOf(page), idx)
        self.assertIs(win.tab_widget.currentWidget(), page)

    def test_modifier_preview_and_result(self):
        win = self.new_window()
        for mods, fraction, before, axis in (
                (Qt.KeyboardModifier.ShiftModifier, 1/3, False, Qt.Orientation.Horizontal),
                (Qt.KeyboardModifier.ControlModifier, 2/3, True, Qt.Orientation.Vertical),
                (Qt.KeyboardModifier.NoModifier, .5, True, Qt.Orientation.Horizontal)):
            idx = win._add_new_tab(tab_name="Atlas")
            src = win._add_new_tab(tab_name="Cedar")
            win.tab_widget.setCurrentIndex(idx)
            self.app.processEvents()
            ratio = drag_feedback.share(mods)
            self.assertEqual(ratio, fraction)
            zone = axis, before
            rect = win._split_zone_rect(zone, ratio)
            bounds = win._tab_page_rect()
            dimension = 'width' if axis == Qt.Orientation.Horizontal else 'height'
            self.assertAlmostEqual(getattr(rect, dimension)() / getattr(bounds, dimension)(), fraction, delta=.01)
            win._finish_tab_drag(src, bounds.center(), (win, 'split', zone), ratio)
            QTest.qWait(290)
            parts = win.tab_widget.widget(idx).sizes()
            self.assertAlmostEqual(parts[0 if before else -1] / sum(parts), fraction, delta=.025)

    def test_navigator_hover_and_release(self):
        from window_navigator import WindowNavigatorPanel
        src, dst = self.new_window(), self.new_window()
        idx = src._add_new_tab(tab_name="Orchard")
        term = src.tab_terminals[idx][0]
        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        panel.show()
        panel._refresh_window_list()
        self.app.processEvents()
        listing = panel.window_list
        item = next(listing.item(i) for i in range(listing.count())
                    if panel._resolve_window(listing.item(i)) is dst)
        listing.scrollToItem(item)
        # A long window title can put the full row's center outside the panel.
        viewport = listing.viewport()
        visible = listing.visualItemRect(item).intersected(viewport.rect())
        self.assertFalse(visible.isEmpty())
        self.assertIs(listing.itemAt(visible.center()), item)
        point = viewport.mapToGlobal(visible.center())
        with patch.object(self.window, '_global_window_navigator', panel), \
                patch.object(QApplication, 'topLevelAt', return_value=panel), \
                patch.object(QCursor, 'pos', return_value=point), \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton) as buttons:
            src._begin_tab_drag(idx, point)
            src._tab_drag_timer.timeout.emit()
            self.assertIs(panel._hovered_item, item)
            self.assertIs(term._owner_window, src)
            buttons.return_value = Qt.MouseButton.NoButton
            src._tab_drag_timer.timeout.emit()
            self.assertIs(term._owner_window, dst)
            self.assertIn(term, dst.tab_terminals[dst.tab_widget.currentIndex()])
            self.assertIsNone(panel._hovered_item)
        panel.hide()

    def test_detach_reserves_sidebar_before_loading_content(self):
        import tempfile
        src = self.new_window()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name in ('git', 'explorer'):
            with self.subTest(name=name):
                src._apply_sidebar_panel(name)
                self.app.processEvents()
                index = src._add_new_tab(tab_name='Orchard', tab_cwd=folder.name)
                width = src.sidebar_splitter.sizes()[0]
                child = src._detach_tab(index)
                try:
                    self.assertEqual(child._current_sidebar_panel(), name)
                    self.assertFalse(hasattr(child, name + '_panel'))
                    self.assertEqual(child._main_content_stack.count(), 1)
                    self.wait_for_cleanup(lambda: hasattr(child, name + '_panel'))
                    self.assertEqual(child.sidebar_splitter.sizes()[0], width)
                    self.assertEqual(child._main_content_stack.count(), 1)
                    if name == 'git':
                        self.assertEqual(child._git_picker.workspace, os.path.realpath(folder.name))
                        child._show_git_output('Harvest', 'Done')
                        self.assertEqual(child._main_content_stack.currentWidget(), child.git_output_view)
                        self.assertEqual(child._main_content_stack.count(), 2)
                    else:
                        self.assertTrue(os.path.samefile(child.explorer_panel._current_path, folder.name))
                finally:
                    child._force_closing = True
                    child.close()

    def test_navigator_move_supersedes_detach_alignment(self):
        from window_group_move import GroupMoveSession
        src = self.new_window()
        src.showNormal()
        src.resize(1000, 700)
        src.move(src.screen().availableGeometry().topLeft() + QPoint(15, 0))
        self.app.processEvents()
        child = src._detach_tab(src._add_new_tab(tab_name='Orchid'))
        try:
            self.wait_for_cleanup(lambda: child.windowOpacity() > 0)
            # X11 may add decorations after the window first becomes visible.
            # Measure both ends of the drag in client coordinates.
            origin = child.geometry().topLeft()
            start = child.frameGeometry().center()
            # On a small Mac desktop the minimum-height window can already
            # touch the Dock. Move horizontally to test alignment, not Dock clamping.
            end = start + QPoint(65, 0)
            move = GroupMoveSession([child], start)
            move.drag_to(end)
            move.finish(end)
            placed = origin + (end - start)
            self.wait_for_cleanup(lambda: child.geometry().topLeft() == placed)
            QTest.qWait(550)
            self.assertEqual(child.geometry().topLeft(), placed)
        finally:
            child._force_closing = True
            child.close()

    def test_detach_respects_sidebar_switch_before_first_paint(self):
        src = self.new_window()
        src._apply_sidebar_panel('git')
        child = src._detach_tab(src._add_new_tab(tab_name='Brook'))
        try:
            child._apply_sidebar_panel('explorer')
            QTest.qWait(150)
            self.assertTrue(child.explorer_panel.isVisible())
            self.assertFalse(hasattr(child, 'git_panel'))
            self.assertFalse(child._git_picker.workspace)
        finally:
            child._force_closing = True
            child.close()

    def test_navigator_detach_live_tab_cancel_restore_and_undo(self):
        import sys
        import tempfile
        from window_navigator import WindowNavigatorPanel
        from PyQt6.QtWidgets import QLabel
        from PyQt6.QtCore import QRect
        from i18n import t
        src = self.new_window()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        index = src._add_new_tab(tab_name='Meadow', tab_cwd=folder.name)
        left, right = self.split_pair(src)
        right.start_process([sys.executable, '-u', '-c', "print('ready'); print(input()); input()"],
                            cwd=folder.name)
        self.addCleanup(self.stop_live_pane, right)
        self.wait_for_cleanup(lambda: 'ready' in right.get_content())
        backend = right._backend
        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        panel.resize(310, 400)
        panel.move(panel.screen().availableGeometry().center() - panel.rect().center())
        panel.show()
        panel._refresh_window_list()
        self.app.processEvents()
        listing = panel.window_list
        view = listing.viewport()
        item = panel._items_by_window[id(src)]
        current = view.mapToGlobal(listing.visualItemRect(item).intersected(view.rect()).center())
        empty = view.mapToGlobal(view.rect().bottomLeft() + QPoint(25, -15))
        self.assertIsNone(listing.itemAt(view.mapFromGlobal(empty)))
        label = '+  ' + t('tab.drag_detach')
        def badges():
            return [w for w in listing.findChildren(QLabel) if w.isVisible() and w.text() == label]
        with patch.object(self.window, '_global_window_navigator', panel), \
                patch.object(QApplication, 'topLevelAt', return_value=panel), \
                patch.object(QCursor, 'pos', return_value=empty) as cursor, \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton) as buttons:
            src.active_terminal = right
            src._begin_tab_drag(index, empty)
            src._tab_drag_timer.timeout.emit()
            self.assertEqual(len(badges()), 1)
            preview = next(c for c in self.app.topLevelWidgets() if isinstance(c, TabDragPreview)
                           and c.cancel_drag is not None)
            self.assertFalse(preview.frameGeometry().intersects(QRect(panel.mapToGlobal(QPoint()), panel.size())))
            cursor.return_value = current
            src._tab_drag_timer.timeout.emit()
            self.assertTrue(badges()[0].geometry().contains(listing.mapFromGlobal(current)))
            QTest.keyClick(src, Qt.Key.Key_Escape)
            self.assertFalse(badges())
            self.assertIs(src.active_terminal, right)
            self.assertEqual(src.tab_widget.count(), 2)
            src._begin_tab_drag(index, current)
            src._tab_drag_timer.timeout.emit()
            buttons.return_value = Qt.MouseButton.NoButton
            src._tab_drag_timer.timeout.emit()
            self.assertFalse(badges())
        child = right._owner_window
        self.assertIsNot(child, src)
        self.assertEqual(child.tab_terminals[0], [left, right])
        self.assertEqual(child.tab_cwds[0], folder.name)
        self.wait_for_cleanup(lambda: child.geometry() == src.geometry() and child.windowOpacity() > 0)
        self.assertFalse(child.editor_area.panes)
        path = os.path.join(folder.name, 'notes.txt')
        with open(path, 'w') as stream:
            stream.write('Meadow')
        child._open_file_in_editor(path, preview=True)
        self.assertEqual(child.editor_area.active_pane.get_current_file(), path)
        self.assertIs(child.active_terminal, right)
        self.assertIs(right._backend, backend)
        self.assertTrue(right.is_running())
        self.app._layout_undo.button.click()
        self.app.processEvents()
        self.assertEqual(src.tab_terminals[index], [left, right])
        self.assertIs(right._backend, backend)
        panel.hide()

    def test_navigator_blank_and_footer_only_detach_when_possible(self):
        from window_navigator import WindowNavigatorPanel
        src = self.new_window()
        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        panel.show()
        panel._refresh_window_list()
        listing = panel.window_list
        listing.show_drag_hint(True)
        self.app.processEvents()
        view = listing.viewport()
        blank = view.mapToGlobal(view.rect().bottomLeft() + QPoint(15, -5))
        hint = listing.drag_hint_label
        search = panel.search_input.mapToGlobal(panel.search_input.rect().center())
        self.assertIsNone(listing.itemAt(view.mapFromGlobal(blank)))
        with patch.object(self.window, '_global_window_navigator', panel), \
                patch.object(QApplication, 'topLevelAt', return_value=panel), \
                patch.object(QCursor, 'pos', return_value=blank) as cursor, \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.NoButton):
            before = src.geometry()
            src._begin_tab_drag(0, blank)
            src._tab_drag_timer.timeout.emit()
            self.assertEqual(src.geometry(), before)
            term = src.tab_terminals[src._add_new_tab()][0]
            for area in ('search', 'blank', 'footer'):
                point = dict(search=search, blank=blank, footer=hint.mapToGlobal(hint.rect().center()))[area]
                cursor.return_value = point
                src._begin_tab_drag(1, point)
                src._tab_drag_timer.timeout.emit()
                if area == 'search':
                    self.assertIs(term._owner_window, src)
                    continue
                self.assertIsNot(term._owner_window, src, area)
                self.app._layout_undo.button.click()
                self.assertIs(term._owner_window, src)
        panel.hide()

    def test_navigator_detach_pane_from_embedded_current_row(self):
        src = self.new_window()
        left, right = self.split_pair(src)
        with patch.object(self.window, '_navigator_dock_mode', 'embed'), \
                patch.object(self.window, '_global_window_navigator', None):
            src.nav_embed_enabled = True
            src.nav_panel.set_folded(False)
            if not src._file_sidebar_open():
                src._toggle_nav_sidebar_preview()
            src._sync_embedded_nav()
            self.app.processEvents()
            panel = src.nav_panel
            panel._refresh_window_list()
            listing = panel.window_list
            self.assertTrue(listing.isVisible())
            view = listing.viewport()
            item = panel._items_by_window[id(src)]
            point = view.mapToGlobal(listing.visualItemRect(item).intersected(view.rect()).center())
            self.assertIs(listing.itemAt(view.mapFromGlobal(point)), item)
            with patch.object(QApplication, 'topLevelAt', return_value=src), \
                    patch.object(QCursor, 'pos', return_value=point), \
                    patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.NoButton):
                src._begin_pane_drag(right, point)
                src._pane_drag_timer.timeout.emit()
            self.assertIsNot(right._owner_window, src)
            self.assertEqual(src.tab_terminals[0], [left])
            self.app._layout_undo.button.click()
            self.assertEqual(src.tab_terminals[0], [left, right])

    def test_edge_handle_dwell(self):
        from window_navigator import WindowNavigatorPanel
        src = self.new_window()
        panel = WindowNavigatorPanel()
        self.addCleanup(panel.deleteLater)
        edge = panel._edge_tab
        edge.show()
        self.addCleanup(edge.hide)
        point = edge.frameGeometry().center()
        card = TabDragPreview("Juniper")
        self.addCleanup(card.deleteLater)
        navigator = drag_feedback.NavigatorDrop(card)
        with patch.object(edge, 'reveal') as reveal, patch.object(QApplication, 'topLevelAt', return_value=edge):
            self.assertEqual(navigator.hit(src, point, panel)[1], 'stay')
            reveal.assert_not_called()
            navigator.since -= .3
            navigator.hit(src, point, panel)
            reveal.assert_called_once()

    def test_cross_screen_card_stays_on_negative_origin_display(self):
        from PyQt6.QtCore import QRect
        from unittest.mock import Mock
        card = TabDragPreview("Library")
        self.addCleanup(card.deleteLater)
        screen = Mock()
        bounds = QRect(-640, -200, 640, 480)
        screen.availableGeometry.return_value = bounds
        with patch.object(QApplication, 'screenAt', return_value=screen):
            for pos in (bounds.topLeft(), bounds.bottomRight(), bounds.center()):
                card.follow(pos)
                self.assertTrue(bounds.contains(card.frameGeometry()))
                self.assertFalse(card.frameGeometry().contains(pos))

    def test_previous_card_frame_cannot_intercept_split_or_release(self):
        from unittest.mock import Mock
        from PyQt6.QtCore import QRect
        win = self.new_window()
        src = win._add_new_tab(tab_name="Orchid")
        win.tab_widget.setCurrentIndex(0)
        page = win._tab_page_rect()
        pos = page.center() + QPoint(page.width() // 4, 60)
        screen = Mock()
        screen.availableGeometry.return_value = QRect(page.topLeft(), page.size() * 2)

        def top_at(point):
            # Cocoa includes transparent tool windows in topLevelAt.
            if card.isVisible() and card.frameGeometry().contains(point):
                return card
            return win

        with patch.object(QApplication, 'screenAt', return_value=screen), \
                patch.object(QCursor, 'pos', side_effect=lambda: QPoint(pos)), \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton):
            win._begin_tab_drag(src, pos)
            card = next(c for c in self.app.topLevelWidgets() if isinstance(c, TabDragPreview)
                        and c.cancel_drag is not None)
            with patch.object(QApplication, 'topLevelAt', side_effect=top_at):
                for step in range(6):
                    if step:
                        self.assertIs(top_at(pos), card)
                    win._tab_drag_timer.timeout.emit()
                    self.assertTrue(win._tab_drop_hint.isVisible())
                    self.assertIs(top_at(pos), win)
                    pos += QPoint(5, 0)
                self.assertIs(top_at(pos), card)
                card.release_point = pos
                win._tab_drag_timer.timeout.emit()
        self.assertEqual(win.tab_widget.count(), 1)
        self.assertEqual(len(win.tab_terminals[0]), 2)

    def test_release_before_first_frame(self):
        win = self.new_window()
        src = win._add_new_tab(tab_name="Birch")
        win.tab_widget.setCurrentIndex(src)
        point = win._tab_page_rect().center()
        point.setX(win._tab_page_rect().right() - 8)
        with patch.object(QApplication, 'topLevelAt', return_value=win), \
                patch.object(QCursor, 'pos', return_value=point), \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.NoButton):
            win._begin_tab_drag(src, point)
            win._tab_drag_timer.timeout.emit()
        self.assertEqual(win.tab_widget.count(), 1)
        self.assertEqual(win.tab_widget.currentWidget().count(), 2)

    def test_release_event_beats_last_polled_position(self):
        from PyQt6.QtCore import QEvent, QPointF
        from PyQt6.QtGui import QMouseEvent
        win = self.new_window()
        src = win._add_new_tab(tab_name="Birch")
        win.tab_widget.setCurrentIndex(src)
        bar = win.tab_widget.tabBar()
        start = bar.tabRect(src).center()
        end = win._tab_page_rect().bottomRight() - QPoint(3, 100)
        left = Qt.MouseButton.LeftButton

        def mouse(kind, local, held, modifiers=Qt.KeyboardModifier.NoModifier):
            button = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else left
            self.app.sendEvent(bar, QMouseEvent(kind, QPointF(local), QPointF(bar.mapToGlobal(local)),
                                                 button, held, modifiers))

        with patch.object(QApplication, 'topLevelAt', return_value=win), \
                patch.object(QCursor, 'pos', return_value=win._tab_page_rect().center()), \
                patch.object(QApplication, 'mouseButtons', return_value=left):
            mouse(QEvent.Type.MouseButtonPress, start, left)
            mouse(QEvent.Type.MouseMove, start + QPoint(0, 60), left)
            win._tab_drag_timer.timeout.emit()
            mouse(QEvent.Type.MouseButtonRelease, bar.mapFromGlobal(end), Qt.MouseButton.NoButton,
                  Qt.KeyboardModifier.ShiftModifier)
            win._tab_drag_timer.timeout.emit()
        self.assertEqual(win.tab_widget.count(), 1)
        parts = win.tab_widget.currentWidget().sizes()
        self.assertEqual(len(parts), 2)
        self.assertAlmostEqual(parts[1] / sum(parts), 1/3, delta=.025)

    def test_pane_to_empty_tab_strip_releases_preview_without_cyclic_gc(self):
        import gc
        import time
        import weakref
        from PyQt6.QtCore import QThread

        win = self.new_window()
        with patch.object(win, '_start_split_process'):
            win._split_current_tab(whole_tab=True)
        self.app.processEvents()
        pane = win.tab_terminals[0][-1]
        strip = win._tab_drop_strip_rect()
        pos = QPoint(strip.right() - 100, strip.center().y())
        self.assertIsNone(win._tab_insert_index_at(pos))
        destroyed = []
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            with patch.object(QApplication, 'topLevelAt', return_value=win), \
                    patch.object(QCursor, 'pos', return_value=pos), \
                    patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton) as buttons:
                win._begin_pane_drag(pane, pos)
                win._pane_drag_timer.timeout.emit()
                card = next(c for c in self.app.topLevelWidgets() if isinstance(c, TabDragPreview)
                            and c.cancel_drag is not None)
                card.destroyed.connect(lambda: destroyed.append(QThread.currentThread()))
                ref = weakref.ref(card)
                del card
                buttons.return_value = Qt.MouseButton.NoButton
                win._pane_drag_timer.timeout.emit()
            self.assertEqual(win.tab_terminals[1], [pane])
            deadline = time.monotonic() + 2
            while ref() is not None and time.monotonic() < deadline:
                QTest.qWait(20)
            self.assertEqual(destroyed, [self.app.thread()])
            self.assertIsNone(ref())
        finally:
            if was_enabled:
                gc.enable()

    def split_pair(self, win):
        with patch.object(win, '_start_split_process'):
            win._split_current_tab(whole_tab=True)
        self.app.processEvents()
        return tuple(win.tab_terminals[win.tab_widget.currentIndex()])

    def test_replace_drag_and_close_target(self):
        win, dst = self.new_window(), self.new_window()
        a, b = self.split_pair(win)
        pos = dst._tab_page_rect().center()
        with patch.object(QApplication, 'topLevelAt', return_value=dst), \
                patch.object(QCursor, 'pos', return_value=pos), \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton):
            win._begin_tab_drag(0, pos)
            win._begin_pane_drag(b, pos)
            self.assertFalse(win._tab_drag_timer.isActive())
            win._pane_drag_timer.timeout.emit()
            self.assertTrue(dst._tab_drop_hint.isVisible())
            dst._force_closing = True
            dst.close()
            self.assertIsNone(getattr(self.app, '_active_layout_drag', None))
            self.assertFalse(win._pane_drag_timer.isActive())
            self.assertEqual(win.tab_terminals[0], [a, b])

    def test_pane_desktop_then_other_window_center(self):
        win, dst = self.new_window(), self.new_window()
        a, b = self.split_pair(win)
        with patch.object(QApplication, 'topLevelAt', return_value=dst):
            center = dst._tab_page_rect().center()
            self.assertEqual(win._layout_hit(center, 0, b), (dst, 'page', None))
        new = win._finish_pane_drag(b, QPoint(150, 180), None)
        self.assertIsNotNone(new)
        self.addCleanup(new.deleteLater)
        self.assertIs(b._owner_window, new)
        self.assertEqual(win.tab_terminals[0], [a])
        new._finish_pane_drag(b, center, (dst, 'page', None))
        self.assertEqual(dst.tab_terminals[1], [b])
        self.assertIs(b._owner_window, dst)
        self.app.processEvents()

    def drop(self, win, idx, hit, pane=None):
        point = (hit[0] if hit else win)._tab_page_rect().center()
        with patch.object(win, '_layout_hit', return_value=hit), \
                patch.object(QCursor, 'pos', return_value=point), \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.NoButton):
            win._start_layout_drag(idx, pane)
            (win._pane_drag_timer if pane else win._tab_drag_timer).timeout.emit()
        self.app.processEvents()
        undo = self.app._layout_undo
        self.assertIsNotNone(undo)
        return undo

    def test_desktop_undo_restores_live_panes_sizes_and_focus(self):
        win = self.new_window()
        a, b = self.split_pair(win)
        win.tab_widget.widget(0).setSizes([400, 600])
        before = win.tab_widget.widget(0).sizes()
        win.active_terminal = b
        undo = self.drop(win, 0, None, b)
        child = b._owner_window
        self.assertIsNot(child, win)
        self.addCleanup(lambda: None if sip.isdeleted(child) else child.deleteLater())
        undo.button.click()
        self.app.processEvents()
        self.assertIsNone(self.app._layout_undo)
        self.assertIs(b._owner_window, win)
        self.assertEqual(win.tab_terminals[0], [a, b])
        self.assertEqual(win.tab_widget.widget(0).sizes(), before)
        self.assertIs(win.active_terminal, b)
        self.assertTrue(sip.isdeleted(child) or not child.isVisible())

    def test_undo_last_tab_back_to_original_window(self):
        src, dst = self.new_window(), self.new_window()
        term = src.active_terminal
        undo = self.drop(src, 0, (dst, 'page', None))
        self.assertFalse(src.isVisible())
        self.assertIs(term._owner_window, dst)
        undo.button.click()
        self.app.processEvents()
        self.assertTrue(src.isVisible())
        self.assertIs(term._owner_window, src)
        self.assertEqual(dst.tab_widget.count(), 1)
        self.assertEqual(src.tab_terminals[0], [term])

    def test_undo_nested_cross_window_merge(self):
        import layout_undo
        src, dst = self.new_window(), self.new_window()
        self.split_pair(dst)
        left, right = self.split_pair(src)
        src._add_new_tab(tab_name='Notes')
        original = layout_undo.shapes(src), layout_undo.shapes(dst)
        undo = self.drop(src, 0, (dst, 'split', (Qt.Orientation.Vertical, True)))
        self.assertIs(left._owner_window, dst)
        undo.button.click()
        self.app.processEvents()
        self.assertEqual(original, (layout_undo.shapes(src), layout_undo.shapes(dst)))
        self.assertIs(right._owner_window, src)

    def test_stale_undo_keeps_new_tab(self):
        src, dst = self.new_window(), self.new_window()
        a, b = self.split_pair(src)
        undo = self.drop(src, 0, (dst, 'page', None), b)
        idx = dst._add_new_tab(tab_name='Notes')
        undo.button.click()
        self.assertEqual(dst.tab_widget.tabText(idx), 'Notes')
        self.assertIs(b._owner_window, dst)
        self.assertEqual(src.tab_terminals[0], [a])

    def test_release_sticks_only_within_same_target(self):
        win = self.new_window()
        pos = win._tab_page_rect().center()
        side = win, 'split', (Qt.Orientation.Horizontal, True)
        middle = win, 'page', None
        state = {}
        drag_feedback.sticky_zone(state, side, pos)
        state['hit'] = None  # visual hint is cleared before release
        self.assertEqual(drag_feedback.sticky_zone(state, middle, pos + QPoint(7, 0)), side)
        self.assertEqual(drag_feedback.sticky_zone(state, middle, pos + QPoint(11, 0)), middle)

    def test_scroll_dwell_and_reverse(self):
        from PyQt6.QtWidgets import QListWidget, QTabBar
        bar, listing = QTabBar(), QListWidget()
        for widget in (bar, listing):
            self.addCleanup(widget.deleteLater)
        bar.setUsesScrollButtons(True)
        for i in range(35):
            bar.addTab(f'Notebook {i}')
            listing.addItem(f'Notebook {i}')
        bar.resize(260, 36)
        listing.resize(220, 140)
        bar.show()
        listing.show()
        self.app.processEvents()
        scroll = drag_feedback.EdgeScroll()
        x = bar.tabRect(0).x()
        edge = bar.mapToGlobal(QPoint(bar.width() - 4, 12))
        self.assertFalse(scroll.tabs(bar, edge))
        scroll.next_step = 0
        self.assertTrue(scroll.tabs(bar, edge))
        self.assertLess(bar.tabRect(0).x(), x)
        for mode in (listing.ScrollMode.ScrollPerItem, listing.ScrollMode.ScrollPerPixel):
            listing.setVerticalScrollMode(mode)
            step = listing.sizeHintForRow(0) if mode == listing.ScrollMode.ScrollPerPixel else 1
            for y, expected in ((listing.viewport().height() - 2, step), (2, 0)):
                point = QPoint(10, y)
                scroll.rows(listing, point)
                scroll.next_step = 0
                scroll.rows(listing, point)
                self.assertEqual(listing.verticalScrollBar().value(), expected)

    def test_scroll_with_icon_only_buttons(self):
        from PyQt6.QtWidgets import QTabBar, QToolButton
        bar = QTabBar()
        self.addCleanup(bar.deleteLater)
        bar.setUsesScrollButtons(True)
        for i in range(35):
            bar.addTab(f'Journal {i}')
        bar.resize(260, 36)
        bar.show()
        self.app.processEvents()
        for button in bar.findChildren(QToolButton):
            button.setArrowType(Qt.ArrowType.NoArrow)
        scroll = drag_feedback.EdgeScroll()
        self.app.processEvents()
        right = bar.mapToGlobal(QPoint(bar.width() - 4, 12))
        left = bar.mapToGlobal(QPoint(4, 12))
        start = bar.tabRect(0).x()
        self.assertFalse(scroll.tabs(bar, right))
        scroll.next_step = 0
        self.assertTrue(scroll.tabs(bar, right))
        self.assertLess(bar.tabRect(0).x(), start)

        # A native step can reveal a partially clipped tab. The reverse
        # trip may take more than one click, depending on the style.
        self.assertFalse(scroll.tabs(bar, left))
        for _ in range(bar.count()):
            before = bar.tabRect(0).x()
            scroll.next_step = 0
            if not scroll.tabs(bar, left):
                break
            self.assertGreater(bar.tabRect(0).x(), before)
        else:
            self.fail('Scrolling did not stop at the first tab')
        self.assertTrue(bar.rect().contains(bar.tabRect(0)))

    def test_card_avoids_label(self):
        from PyQt6.QtCore import QRect
        card = TabDragPreview('Notebook')
        self.addCleanup(card.deleteLater)
        bounds = card.screen().availableGeometry()
        pos = bounds.topLeft() + QPoint(50, 50)
        label = QRect(pos, card.size())
        card.follow(pos, label)
        self.assertFalse(card.frameGeometry().intersects(label))
        self.assertTrue(bounds.contains(card.frameGeometry()))

    def test_undo_last_pane_into_split(self):
        src, dst = self.new_window(), self.new_window()
        pane = src.tab_terminals[0][0]
        zone = dst.tab_terminals[0][0], Qt.Orientation.Horizontal, False
        undo = self.drop(src, 0, (dst, 'pane', zone), pane)
        self.assertTrue(undo.parked)
        undo.button.click()
        self.assertIs(pane._owner_window, src)
        self.assertEqual(src.tab_terminals[0], [pane])

    def test_repeat_moves_with_live_input(self):
        import sys
        import tempfile
        from pathlib import Path

        def wait_for(predicate):
            for _ in range(250):
                if predicate():
                    return
                QTest.qWait(20)
            self.fail('Timed out waiting for the test terminal')

        src, dst = self.new_window(), self.new_window()
        fixed, pane = self.split_pair(src)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        result = Path(folder.name, 'line.txt')
        command = (
            "import pathlib, threading, time\n"
            "def output():\n"
            "    for i in range(2000):\n"
            "        print(i, flush=True)\n"
            "        time.sleep(.025)\n"
            "threading.Thread(target=output, daemon=True).start()\n"
            "pathlib.Path('ready').touch()\n"
            "pathlib.Path('line.txt').write_text(input())\n"
        )
        pane.start_process([sys.executable, '-u', '-c', command], cwd=folder.name)
        self.addCleanup(self.stop_live_pane, pane)
        wait_for(lambda: Path(folder.name, 'ready').exists())
        backend = pane._backend
        backend.write(b'birch')
        zone = fixed, Qt.Orientation.Horizontal, False
        for i in range(100):
            if i % 10 == 0:
                with patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton), \
                        patch.object(src, '_layout_hit', return_value=(dst, 'page', None)):
                    src._start_layout_drag(0, pane)
                    src._pane_drag_timer.timeout.emit()
                    self.app._active_layout_drag['cancel']()
            self.drop(src, 0, (dst, 'page', None), pane)
            self.assertIs(pane._owner_window, dst)
            self.drop(dst, 1, (src, 'pane', zone), pane)
            self.assertIs(pane._owner_window, src)
            self.assertEqual(src.tab_terminals[0], [fixed, pane])
            self.assertEqual(dst.tab_widget.count(), 1)
            self.assertIs(pane._backend, backend)
            self.assertTrue(backend.is_running)
            QTest.qWait(1)
        backend.write(b' tree\r')
        wait_for(lambda: result.exists() and result.stat().st_size)
        self.assertEqual(result.read_text(), 'birch tree')
        wait_for(lambda: not backend.is_running)
        QTest.qWait(300)
        self.assertFalse(TabDragPreview._settling)
        self.assertIsNone(self.app._active_layout_drag)

    def test_failed_desktop_creation_recovers_live_split(self):
        import layout_undo
        src = self.new_window()
        fixed, pane = self.split_pair(src)
        before = layout_undo.shapes(src)
        with patch.object(self.window, '__init__', side_effect=RuntimeError('window unavailable')), \
                patch.object(src, '_layout_hit', return_value=None), \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.NoButton):
            src._start_layout_drag(0, pane)
            src._pane_drag_timer.timeout.emit()
        self.app.processEvents()
        self.assertEqual(layout_undo.shapes(src), before)
        self.assertEqual(src.tab_terminals[0], [fixed, pane])
        self.assertTrue(pane.updatesEnabled())
        self.assertIsNone(self.app._active_layout_drag)

    def test_desktop_round_trips_dispose_empty_windows(self):
        import weakref
        from PyQt6.QtCore import QTimer

        src = self.new_window()
        fixed, pane = self.split_pair(src)
        zone = fixed, Qt.Orientation.Horizontal, False
        refs = []
        for _ in range(int(os.environ.get('STELLAR_TEST_DESKTOP_ROUNDS', '4'))):
            self.drop(src, 0, None, pane)
            child = pane._owner_window
            self.assertIsNot(child, src)
            refs.append(weakref.ref(child))
            undo = self.drop(child, 0, (src, 'pane', zone), pane)
            timer = undo.button.findChild(QTimer)
            self.assertEqual(timer.interval(), 8000)
            timer.timeout.emit()
            del child, undo
            QTest.qWait(5)
            self.assertIsNone(self.app._layout_undo)
            self.assertEqual(src.tab_terminals[0], [fixed, pane])
            self.assertIs(pane._owner_window, src)
        self.wait_for_cleanup(lambda: not TabDragPreview._settling)
        self.assertTrue(all(r() is None or sip.isdeleted(r()) for r in refs))

    def start_api(self, win, index, term):
        from PyQt6.QtTest import QSignalSpy
        manager = win.openai_server_manager
        started = QSignalSpy(manager.server_started)
        errors = QSignalSpy(manager.server_error)
        self.addCleanup(manager.stop_all)
        # Let the actual listening socket claim an ephemeral port atomically.
        # A probe socket leaves a race between close() and the server thread.
        with patch.dict(os.environ, STELLAR_OPENAI_API_KEY=''), \
                patch.object(manager.port_allocator, 'allocate', return_value=0), \
                patch('main_window.QMessageBox.warning'):
            manager.start_server(index, term)
            self.assertTrue(len(started) or started.wait(5000), list(errors))
        self.assertFalse(list(errors))
        tab, port = started[0]
        self.assertEqual(tab, index)
        self.assertGreater(port, 0)
        server = manager.servers[index]
        server.config.port = port
        manager.port_allocator.allocated[index] = port
        return server

    def test_live_api_and_recording_follow_pane_and_undo(self):
        from http.client import HTTPConnection
        src, dst = self.new_window(), self.new_window()
        fixed, pane = self.split_pair(src)
        src.active_terminal = pane
        with patch.object(pane, 'is_running', return_value=True):
            src._toggle_terminal_recording()
        session = src.session_manager.current_session
        pane.output_recorded.emit('first')
        server = self.start_api(src, 0, pane)
        src._toggle_clear_after_query(0, True)
        other = self.start_api(dst, 0, dst.terminal)

        def check(owner, idx):
            self.assertIs(owner.openai_server_manager.servers[idx], server)
            self.assertIs(owner._recording_terminal, pane)
            self.assertIs(owner.tab_sessions[idx], session)
            self.assertTrue(owner.api_server_clear_after_query[idx])
            self.assertTrue(owner.auto_save_timer.isActive())
            self.assertIs(dst.openai_server_manager.servers[0], other)
            conn = HTTPConnection('127.0.0.1', server.config.port, timeout=3)
            try:
                conn.request('GET', '/v1/models')
                self.assertEqual(conn.getresponse().status, 200)
            finally:
                conn.close()

        undo = self.drop(src, 0, (dst, 'page', None), pane)
        check(dst, 1)
        fixed.output_recorded.emit('excluded')
        pane.output_recorded.emit('second')
        undo.button.click()
        check(src, 0)
        pane.output_recorded.emit('third')
        src._stop_terminal_recording()
        self.assertEqual(''.join(e.content for e in session.entries), 'firstsecondthird')

    def test_navigator_merge_order_split_api_and_recording(self):
        from PyQt6.QtCore import QEvent, QPointF
        from PyQt6.QtGui import QMouseEvent
        from window_navigator import WindowNavigatorPanel
        import layout_undo
        from i18n import t
        src, dst = self.new_window(), self.new_window()
        fixed, pane = self.split_pair(src)
        src.active_terminal = pane
        import sys
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pane.start_process([sys.executable, '-u', '-c', "print('ready'); input()"], cwd=folder.name)
        self.addCleanup(self.stop_live_pane, pane)
        self.wait_for_cleanup(lambda: 'ready' in pane.get_content())
        backend = pane._backend
        src._toggle_terminal_recording()
        session = src.session_manager.current_session
        src._add_new_tab(tab_name='Orchard')
        server = self.start_api(src, 1, src.terminal)
        dst._add_new_tab(tab_name='Market')
        _, destination_pane = self.split_pair(dst)
        dst.active_terminal = destination_pane
        destination_pane.setFocus()
        src.tab_widget.setCurrentIndex(0)
        src.active_terminal = pane
        pane.setFocus()
        before = layout_undo.shapes(src), layout_undo.shapes(dst)
        original_geometry = src.geometry()
        pages = [dst.tab_widget.widget(0), src.tab_widget.widget(0),
                 src.tab_widget.widget(1), dst.tab_widget.widget(1)]
        nav = WindowNavigatorPanel()
        self.addCleanup(nav.deleteLater)
        nav.show()
        self.app.processEvents()
        lw = nav.window_list
        lw.setCurrentItem(nav._items_by_window[id(src)])
        bar = dst.tab_widget.tabBar()
        pos = bar.mapToGlobal(bar.tabRect(1).topLeft() + QPoint(3, 5))
        nav.move(pos + QPoint(80, 80))
        def send(kind, buttons):
            local = lw.viewport().mapFromGlobal(pos)
            self.app.sendEvent(lw.viewport(), QMouseEvent(
                kind, QPointF(local), QPointF(pos), Qt.MouseButton.LeftButton,
                buttons, Qt.KeyboardModifier.NoModifier))
        with patch.object(QApplication, 'topLevelAt', return_value=dst):
            button = dst.new_tab_btn
            self.assertIsNone(nav._merge_target(id(src), button.mapToGlobal(button.rect().center())))
            self.assertIsNone(nav._merge_target(id(src), dst._tab_page_rect().center()))
            self.assertIsNone(nav._merge_target(id(dst), pos))
            lw.startDrag(Qt.DropAction.MoveAction)
            send(QEvent.Type.MouseMove, Qt.MouseButton.LeftButton)
            self.assertTrue(dst._tab_drop_hint.isVisible())
            self.assertEqual(lw._ghost._action, t('tab.merge_all', count=2))
            self.app.sendEvent(lw.viewport(), QEvent(QEvent.Type.UngrabMouse))
            self.assertFalse(dst._tab_drop_hint.isVisible())
            send(QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)
            self.assertEqual(src.tab_widget.count(), 2)
            lw.startDrag(Qt.DropAction.MoveAction)
            send(QEvent.Type.MouseMove, Qt.MouseButton.LeftButton)
            send(QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)
        self.assertFalse(dst._tab_drop_hint.isVisible())
        self.assertEqual(src.tab_widget.count(), 0)
        self.assertEqual([dst.tab_widget.widget(i) for i in range(4)], pages)
        self.assertIs(dst.tab_widget.currentWidget(), pages[1])
        self.assertEqual(set(dst.tab_terminals[1]), {fixed, pane})
        self.assertIs(dst.openai_server_manager.servers[2], server)
        self.assertIs(dst._recording_terminal, pane)
        self.assertIs(pane._backend, backend)
        self.assertTrue(pane.is_running())
        self.assertIs(dst.tab_sessions[1], session)
        self.app.processEvents()
        self.assertTrue(sip.isdeleted(src) or not src.isVisible())

        self.assertIs(dst.active_terminal, pane)
        undo = self.app._layout_undo
        self.assertTrue(undo.button.isVisible())
        undo.button.click()
        self.app.processEvents()
        self.assertTrue(src.isVisible())
        self.assertEqual(src.geometry(), original_geometry)
        self.assertEqual((layout_undo.shapes(src), layout_undo.shapes(dst)), before)
        self.assertEqual((src.tab_widget.currentIndex(), dst.tab_widget.currentIndex()), (0, 1))
        self.assertIs(src.active_terminal, pane)
        self.assertIs(dst.active_terminal, destination_pane)
        self.assertIs(src._recording_terminal, pane)
        self.assertIs(src.tab_sessions[0], session)
        self.assertIs(src.openai_server_manager.servers[1], server)
        self.assertTrue(layout_undo.replay(dst, redo=True))
        self.app.processEvents()
        self.assertIs(dst.openai_server_manager.servers[2], server)
        self.assertIs(dst.active_terminal, pane)
        self.assertIs(dst._recording_terminal, pane)
        self.assertIs(pane._backend, backend)
        self.assertTrue(pane.is_running())

    def test_navigator_merge_input_and_history_after_button_expires(self):
        import layout_undo
        import sys
        import tempfile
        src, dst = self.new_window(), self.new_window()
        left, right = self.split_pair(src)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for pane in (left, right):
            pane.start_process([sys.executable, '-u', '-c',
                                "print('ready')\nwhile True: print('received', input())"],
                               cwd=folder.name)
            self.addCleanup(self.stop_live_pane, pane)
        self.wait_for_cleanup(lambda: all('ready' in p.get_content() for p in (left, right)))
        backends = left._backend, right._backend
        src.raise_()
        src.activateWindow()
        right.setFocus()
        self.wait_for_cleanup(right.hasFocus)
        self.assertIs(src.active_terminal, right)

        def check_input(owner, word):
            self.wait_for_cleanup(right.hasFocus)
            self.assertIs(owner.active_terminal, right)
            self.assertEqual((left._backend, right._backend), backends)
            QTest.keyClicks(self.app.focusWidget(), word)
            QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Return)
            self.wait_for_cleanup(lambda: 'received ' + word in right.get_content())
            self.assertNotIn(word, left.get_content())

        self.assertTrue(dst._merge_window_tabs(src, dst._tab_drop_strip_rect().center()))
        check_input(dst, 'peach')
        self.app._layout_undo.button.deadline.timeout.emit()
        self.wait_for_cleanup(lambda: sip.isdeleted(src))
        self.assertTrue(layout_undo.replay(dst))
        restored = right._owner_window
        self.assertIsNot(restored, dst)
        check_input(restored, 'plum')
        self.assertTrue(layout_undo.replay(dst, redo=True))
        check_input(dst, 'pear')

    def test_navigator_merge_conflict_preserves_every_tab(self):
        src, dst = self.new_window(), self.new_window()
        src._add_new_tab(tab_name='Harbor')
        for win in (src, dst):
            with patch.object(win.terminal, 'is_running', return_value=True):
                win._toggle_terminal_recording()
        self.assertEqual(dst._window_merge_error(src), 'tab.record_conflict')
        self.assertFalse(dst._merge_window_tabs(src, dst._tab_drop_strip_rect().center()))
        self.assertEqual((src.tab_widget.count(), dst.tab_widget.count()), (2, 1))
        for win in (src, dst):
            self.assertIs(win._recording_terminal, win.terminal)

    def test_busy_merge_keeps_both_services(self):
        src, dst = self.new_window(), self.new_window()
        a = self.start_api(src, 0, src.terminal)
        b = self.start_api(dst, 0, dst.terminal)
        import layout_transfer
        hit = dst, 'split', (Qt.Orientation.Horizontal, False)
        self.assertEqual(layout_transfer.preview_error(src, 0, None, hit, False), 'tab.api_conflict')
        self.assertFalse(dst._merge_tab_into_split(src, 0, 0, Qt.Orientation.Horizontal))
        self.assertIs(src.openai_server_manager.servers[0], a)
        self.assertIs(dst.openai_server_manager.servers[0], b)
        self.assertTrue(src.statusbar.currentMessage())

    def test_undo_pause_and_keep_renamed_tab(self):
        from PyQt6.QtCore import QEvent, QPointF
        from PyQt6.QtGui import QEnterEvent
        src, dst = self.new_window(), self.new_window()
        src._add_new_tab(tab_name='Notes')
        undo = self.drop(src, 1, (dst, 'page', None))
        button = undo.button
        self.app.sendEvent(button, QEnterEvent(QPointF(), QPointF(), QPointF()))
        self.assertFalse(button.deadline.isActive())
        self.app.sendEvent(button, QEvent(QEvent.Type.Leave))
        self.assertTrue(button.deadline.isActive())
        dst._apply_tab_name(1, 'Atlas')
        button.click()
        self.assertEqual(src.tab_widget.tabText(1), 'Atlas')
        self.assertEqual(src.tab_widget.widget(1)._custom_tab_name, 'Atlas')

    def test_cross_window_hover_cancel_restores_target_focus(self):
        src, dst = self.new_window(), self.new_window()
        _, moving = self.split_pair(src)
        dst._add_new_tab(tab_name='Atlas')
        _, selected = self.split_pair(dst)
        dst.active_terminal = selected
        bar = dst.tab_widget.tabBar()
        point = bar.mapToGlobal(bar.tabRect(0).center())
        with patch.object(QCursor, 'pos', return_value=point), \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton), \
                patch.object(src, '_layout_hit', return_value=(dst, 'strip', None)):
            src._start_layout_drag(0, moving)
            src._pane_drag_timer.timeout.emit()
            self.app._active_layout_drag['hover_since'] -= 1
            src._pane_drag_timer.timeout.emit()
            self.assertEqual(dst.tab_widget.currentIndex(), 0)
            self.app._active_layout_drag['cancel']()
        self.assertEqual(dst.tab_widget.currentIndex(), 1)
        self.assertIs(dst.active_terminal, selected)
        self.assertIs(moving._owner_window, src)

    def test_alt_swap_live_windows_and_undo(self):
        src, dst = self.new_window(), self.new_window()
        a, b = self.split_pair(src)
        c, d = self.split_pair(dst)
        original = [w.tab_widget.widget(0).sizes() for w in (src, dst)]
        with patch.object(QApplication, 'keyboardModifiers', return_value=Qt.KeyboardModifier.AltModifier), \
                patch.object(dst, '_pane_at', return_value=c):
            undo = self.drop(src, 0, (dst, 'page', None), b)
        self.assertEqual(src.tab_terminals[0], [a, c])
        self.assertEqual(dst.tab_terminals[0], [b, d])
        self.assertIs(c._owner_window, src)
        self.assertIs(b._owner_window, dst)
        self.assertEqual(original, [w.tab_widget.widget(0).sizes() for w in (src, dst)])
        undo.button.click()
        self.assertEqual(src.tab_terminals[0], [a, b])
        self.assertEqual(dst.tab_terminals[0], [c, d])

    def test_double_click_zoom_nested_and_save_unzoomed(self):
        import tab_layout
        win = self.new_window()
        left, right = self.split_pair(win)
        with patch.object(win, '_start_split_process'):
            win._split_vertical_current_terminal()
        self.app.processEvents()
        term = win.active_terminal
        root = win.tab_widget.widget(0)
        root.setSizes([360, 840])
        before = drag_feedback.splitter_sizes(root)
        for _ in range(3):
            self.double_click(term._header_bar)
            self.app.processEvents()
            self.assertFalse(left.isVisible())
            self.assertTrue(term.isVisible())
            self.assertEqual(tab_layout.capture_tab(win, 0)['tree']['sizes'], before[0][1])
            self.double_click(term._header_bar)
            self.app.processEvents()
            self.assertTrue(left.isVisible() and right.isVisible())
            self.assertEqual(drag_feedback.splitter_sizes(root), before)

    def test_detach_nested_group_keeps_proportions(self):
        win = self.new_window()
        self.split_pair(win)
        with patch.object(win, '_start_split_process'):
            win._split_vertical_current_terminal()
        self.app.processEvents()
        root = win.tab_widget.widget(0)
        root.setSizes([370, 830])
        win._add_new_tab(tab_name='Atlas')
        before = drag_feedback.splitter_sizes(root)
        undo = self.drop(win, 0, None)
        child = undo.target
        self.assertIs(child.tab_widget.widget(0), root)
        for splitter, sizes in before:
            self.assertAlmostEqual(splitter.sizes()[0] / sum(splitter.sizes()), sizes[0] / sum(sizes), delta=.015)
        undo.button.click()
        self.assertEqual(len(win.tab_terminals[0]), 3)

    def test_repeated_undo_with_two_recorders_and_live_servers(self):
        src, dst = self.new_window(), self.new_window()
        _, b = self.split_pair(src)
        _, d = self.split_pair(dst)
        sessions, servers = [], []
        for win, pane in ((src, b), (dst, d)):
            win.active_terminal = pane
            with patch.object(pane, 'is_running', return_value=True):
                win._toggle_terminal_recording()
            sessions.append(win.session_manager.current_session)
            servers.append(self.start_api(win, 0, pane))
        self.assertFalse(dst._pop_pane_to_tab(src, b))
        for i in range(20):
            with patch.object(QApplication, 'keyboardModifiers', return_value=Qt.KeyboardModifier.AltModifier), \
                    patch.object(dst, '_pane_at', return_value=d):
                undo = self.drop(src, 0, (dst, 'page', None), b)
            self.assertIs(src._recording_terminal, d)
            self.assertIs(dst._recording_terminal, b)
            b.output_recorded.emit('blue')
            d.output_recorded.emit('gold')
            if i % 5 == 0:
                src._auto_save()
                dst._auto_save()
            undo.button.click()
            for j, win in enumerate((src, dst)):
                self.assertIs(win.openai_server_manager.servers[0], servers[j])
                self.assertIs(win.session_manager.current_session, sessions[j])
                self.assertIs(win.tab_sessions[0], sessions[j])
                self.assertTrue(servers[j].isRunning())
        for j, win in enumerate((src, dst)):
            win._stop_terminal_recording()
            win.session_manager.flush()
            saved = win.session_manager.load_session(sessions[j].session_id)
            self.assertEqual(''.join(e.content for e in saved.entries), ('blue', 'gold')[j] * 20)

    def test_preview_and_window_clamp_across_screen_boundaries(self):
        from PyQt6.QtCore import QRect
        from unittest.mock import Mock
        card = TabDragPreview('Atlas')
        self.addCleanup(card.deleteLater)
        for rect in (QRect(-1440, 0, 1440, 900), QRect(0, -900, 1440, 900), QRect(0, 0, 1680, 1050)):
            screen = Mock()
            screen.availableGeometry.return_value = rect
            with patch.object(QApplication, 'screenAt', return_value=screen):
                for pos in (rect.topLeft(), rect.bottomRight()):
                    card.follow(pos)
                    self.assertTrue(rect.contains(card.frameGeometry()))
                    x, y = self.window._clamp_window_pos(pos.x() - 60, pos.y() - 40, 920, 650, pos)
                    self.assertTrue(rect.contains(QRect(x, y, 920, 650)))

    def test_server_shutdown_routes_only_to_new_owner(self):
        from PyQt6.QtTest import QSignalSpy
        src, dst = self.new_window(), self.new_window()
        src._add_new_tab(tab_name='Atlas')
        server = self.start_api(src, 1, src.terminal)
        old = QSignalSpy(src.openai_server_manager.server_stopped)
        new = QSignalSpy(dst.openai_server_manager.server_stopped)
        undo = self.drop(src, 1, (dst, 'strip', None))
        idx = server.tab_index
        self.assertIs(dst.openai_server_manager.servers[idx], server)
        dst.openai_server_manager.stop_server(idx)
        self.assertTrue(len(new) or new.wait(5000))
        self.assertEqual(list(new), [[idx]])
        self.assertFalse(len(old))
        self.assertIsNone(dst.openai_server_manager.get_port(idx))
        undo.button.click()
        self.assertNotIn('[API:', src.tab_widget.tabText(1))
        self.assertFalse(src.openai_server_manager.servers)

    def test_cancel_preserves_enlarged_pane(self):
        win = self.new_window()
        a, b = self.split_pair(win)
        drag_feedback.toggle_zoom(win, b)
        win._start_layout_drag(0, b)
        self.app._active_layout_drag['cancel']()
        self.assertFalse(a.isVisible())
        self.assertTrue(b.isVisible())

    def test_rename_follows_receiving_tab_after_same_window_merge(self):
        for axis in (Qt.Orientation.Horizontal, Qt.Orientation.Vertical):
            win = self.new_window()
            win._apply_tab_name(0, 'Atlas')
            win._add_new_tab(tab_name='Map')
            self.split_pair(win)
            undo = self.drop(win, 0, (win, 'split', (axis, True)))
            win._apply_tab_name(0, 'New map')
            undo.button.click()
            self.assertEqual([win.tab_widget.tabText(i) for i in range(2)], ['Atlas', 'New map'])

    def test_swap_retains_both_renames(self):
        src, dst = self.new_window(), self.new_window()
        _, b = self.split_pair(src)
        c, _ = self.split_pair(dst)
        with patch.object(QApplication, 'keyboardModifiers', return_value=Qt.KeyboardModifier.AltModifier), \
                patch.object(dst, '_pane_at', return_value=c):
            undo = self.drop(src, 0, (dst, 'page', None), b)
        src._apply_tab_name(0, 'Aster')
        dst._apply_tab_name(0, 'Orchid')
        undo.button.click()
        self.assertEqual(src.tab_widget.tabText(0), 'Aster')
        self.assertEqual(dst.tab_widget.tabText(0), 'Orchid')

    def test_five_moves_undo_redo_and_branch(self):
        import layout_undo
        src, dst = self.new_window(), self.new_window()
        fixed, b = self.split_pair(src)
        for i in range(3):
            self.drop(src, 0, (dst, 'page', None), b)
            self.drop(dst, 1, (src, 'pane', (fixed, Qt.Orientation.Horizontal, False)), b)
        self.assertEqual(len(layout_undo.stacks()[0]), 5)
        for key in ('undo', 'redo'):
            for _ in range(5):
                old = b._owner_window
                old.shortcut_actions['pane_' + key].trigger()
                self.assertIsNot(b._owner_window, old)
        src._layout_key_undo()
        self.drop(dst, 1, (src, 'pane', (fixed, Qt.Orientation.Vertical, False)), b)
        self.assertFalse(layout_undo.stacks()[1])

    def test_desktop_redo_after_disposal(self):
        w = self.new_window()
        a, b = self.split_pair(w)
        undo = self.drop(w, 0, None, b)
        child = undo.target
        undo.button.click()
        self.wait_for_cleanup(lambda: sip.isdeleted(child))
        w._layout_key_redo()
        self.app.processEvents()
        new = b._owner_window
        self.assertIsNot(new, w)
        self.assertTrue(new.isVisible())
        new._layout_key_undo()
        self.assertEqual(w.tab_terminals[0], [a, b])

    def test_handle_and_keyboard(self):
        w = self.new_window()
        a, b = self.split_pair(w)
        w.activateWindow()
        a.setFocus()
        w.active_terminal = a
        self.app.processEvents()
        drag_feedback.prepare_drop(w)
        root = w.tab_widget.widget(0)
        root.setSizes([350, 850])
        old = root.sizes()
        self.double_click(root.handle(1))
        self.assertLessEqual(abs(root.sizes()[0] - root.sizes()[1]), 1)
        w._layout_key_undo()
        self.assertEqual(root.sizes(), old)
        w._layout_key_redo()
        self.assertLessEqual(abs(root.sizes()[0] - root.sizes()[1]), 1)
        mods = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.ShiftModifier
        QTest.keyClick(a, Qt.Key.Key_Right, mods)
        self.assertIs(root.widget(1), a)
        QTest.keyClick(a, Qt.Key.Key_S, mods)
        self.assertIs(root.widget(1), b)
        QTest.keyClick(a, Qt.Key.Key_Return, mods)
        self.assertFalse(b.isVisible())

    def test_quick_layout_preserves_terms_and_undo_keeps_extra_shells(self):
        import pane_layout
        win = self.new_window()
        original = win.active_terminal
        with patch.object(win, '_start_split_process') as launch:
            pane_layout.apply(win, pane_layout.preset('grid', 1))
        self.app.processEvents()
        self.assertEqual(launch.call_count, 3)
        terms = list(win.tab_terminals[0])
        self.assertEqual(len(terms), 4)
        self.assertIs(terms[0], original)
        saved = pane_layout.snapshot(win.tab_widget.widget(0))
        self.assertTrue(saved['vertical'])
        self.assertEqual(pane_layout.slots(saved), 4)
        self.assertEqual(set(saved), {'children', 'sizes', 'vertical'})
        win._layout_key_undo()
        self.assertEqual(win.tab_widget.count(), 4)
        self.assertEqual([win.tab_terminals[i][0] for i in range(4)], terms)
        win._layout_key_redo()
        self.assertEqual(win.tab_terminals[0], terms)
        for key in ('main_side', 'horizontal', 'vertical', 'grid'):
            pane_layout.apply(win, pane_layout.preset(key, 4))
            self.app.processEvents()
            self.assertEqual(win.tab_terminals[0], terms)
            self.assertTrue(all(p.isVisible() for p in terms))
        pane_layout.apply(win, pane_layout.preset('horizontal', 2))
        self.assertEqual(win.tab_widget.widget(0).count(), 4)

    def test_save_and_restore_geometry_only(self):
        import app_config
        import pane_layout
        from PyQt6.QtWidgets import QMenu
        win = self.new_window()
        a, b = self.split_pair(win)
        drag_feedback.prepare_drop(win)
        root = win.tab_widget.widget(0)
        root.setSizes([300, 900])
        saved = pane_layout.snapshot(root)
        self.assertTrue(pane_layout.store(win, 'Reading', saved))
        pane_layout.remember(win)
        pane_layout.flush()
        config = app_config.read_config()
        self.assertEqual(config[pane_layout.LAST], saved)
        self.assertEqual(config[pane_layout.TEMPLATES]['Reading'], saved)
        menu = QMenu(win)
        pane_layout.fill(menu, win)
        root.setSizes([600, 600])
        next(action for action in menu.actions() if action.text() == 'Reading').menu().actions()[0].trigger()
        self.assertAlmostEqual(root.sizes()[0] / sum(root.sizes()), .25, delta=.02)
        self.assertTrue(pane_layout.store(win, 'Reading', None))
        self.assertFalse(pane_layout.slots({'vertical': False, 'children': [None], 'sizes': [-1]}))
        self.assertEqual(win.tab_terminals[0], [a, b])

    def test_named_target_restore_button_and_edge_scrolling(self):
        win = self.new_window()
        a, b = self.split_pair(win)
        b.set_split_label('Atlas')
        zone = b, Qt.Orientation.Horizontal, True
        label = drag_feedback.destination_label(win, 'pane', zone, 1 / 3)
        self.assertIn('Atlas', label)
        self.assertIn('33%', label)
        drag_feedback.toggle_zoom(win, b)
        self.assertTrue(b._restore_pane_btn.isVisible())
        b._restore_pane_btn.click()
        self.assertTrue(a.isVisible())
        self.assertFalse(b._restore_pane_btn.isVisible())
        scroll = drag_feedback.EdgeScroll()
        with patch.object(scroll, 'tabs') as tabs:
            scroll.window_edge(win, win.mapToGlobal(QPoint(win.width()-4, win.height()//2)))
            tabs.assert_called_once()

    def test_tab_into_upper_right_of_right_pane_preserves_left(self):
        w = self.new_window()
        left, right = self.split_pair(w)
        w._spring_mode_enabled = False
        drag_feedback.prepare_drop(w)
        root = w.tab_widget.widget(0)
        root.setSizes([440, 660])
        idx = w._add_new_tab(tab_name='Atlas')
        incoming = w.tab_terminals[idx][0]
        w.tab_widget.setCurrentIndex(0)
        self.app.processEvents()
        original = root.sizes()
        point = right.mapToGlobal(QPoint(round(.77 * right.width()), round(.20 * right.height())))
        with patch.object(QApplication, 'topLevelAt', return_value=w), patch.object(QCursor, 'pos', return_value=point), \
                patch.object(QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton) as buttons:
            w._start_layout_drag(idx)
            w._tab_drag_timer.timeout.emit()
            self.assertEqual(self.app._active_layout_drag['hit'], (w, 'pane', (right, Qt.Orientation.Horizontal, False)))
            preview = w._tab_drop_hint.width()
            buttons.return_value = Qt.MouseButton.NoButton
            w._tab_drag_timer.timeout.emit()
        self.app.processEvents()
        self.assertEqual(root.count(), 3)
        self.assertEqual([root.widget(i) for i in range(3)], [left, right, incoming])
        self.assertEqual(root.sizes()[0], original[0])
        self.assertAlmostEqual(root.sizes()[2], preview, delta=2)
        self.app._layout_undo.button.click()
        self.assertEqual(w.tab_widget.widget(0).sizes(), original)
        self.assertEqual(w.tab_terminals[1], [incoming])

    def test_tab_group_into_nested_pane_and_page_edge(self):
        src, dst = self.new_window(), self.new_window()
        a, b = self.split_pair(src)
        left, right = self.split_pair(dst)
        rect = dst._tab_page_rect()
        with patch.object(QApplication, 'topLevelAt', return_value=dst):
            for x, y, axis, before in ((.5, .13, Qt.Orientation.Vertical, True), (.5, .8, Qt.Orientation.Vertical, False),
                                       (.1, .5, Qt.Orientation.Horizontal, True), (.9, .5, Qt.Orientation.Horizontal, False)):
                point = right.mapToGlobal(QPoint(int(x*right.width()), int(y*right.height())))
                hit = src._tab_drop_hit_at(point, 0)
                self.assertEqual(hit, (dst, 'pane', (right, axis, before)))
            self.assertEqual(src._tab_drop_hit_at(right.mapToGlobal(right.rect().center()), 0)[1], 'page')
            self.assertEqual(src._tab_drop_hit_at(QPoint(rect.right()-5, rect.center().y()), 0)[1], 'split')
        undo = self.drop(src, 0, (dst, 'pane', (right, Qt.Orientation.Vertical, False)))
        self.assertIs(dst.tab_widget.widget(0).widget(0), left)
        self.assertIs(a.parent(), b.parent())
        self.assertIs(a.parent().parent(), right.parent())
        undo.button.click()
        self.assertEqual(src.tab_terminals[0], [a, b])

    def test_history_skips_noops_and_leaves_other_sizes(self):
        import layout_undo
        import pane_layout
        w = self.new_window()
        w._spring_mode_enabled = False
        self.split_pair(w)
        w._add_new_tab(tab_name='Map')
        self.split_pair(w)
        w.tab_widget.setCurrentIndex(0)
        pane_layout.apply(w, pane_layout.preset('vertical', 2))
        w.tab_widget.setCurrentIndex(1)
        other = w.tab_widget.widget(1)
        other.setSizes([320, 880])
        size = other.sizes()
        w.tab_widget.setCurrentIndex(0)
        w._layout_key_undo()
        self.assertEqual(other.sizes(), size)
        before = [list(stack) for stack in layout_undo.stacks()]
        data = pane_layout.snapshot(w.tab_widget.widget(0))
        for _ in range(7):
            pane_layout.apply(w, data)
        self.assertEqual(before, [list(stack) for stack in layout_undo.stacks()])
        w._layout_key_redo()
        self.assertEqual(w.tab_widget.widget(0).orientation(), Qt.Orientation.Vertical)
        self.assertEqual(other.sizes(), size)

    def test_gallery_management_and_preview(self):
        import json
        import tempfile
        from pathlib import Path
        import app_config
        import pane_gallery as gallery
        import pane_layout as panes
        from PyQt6.QtWidgets import QListWidget
        w = self.new_window()
        a, b = self.split_pair(w)
        saved = gallery.catalog()
        self.addCleanup(app_config.update_config, {panes.TEMPLATES: saved})
        raw = panes.preset('vertical', 2)
        raw['command'] = 'ignored'
        app_config.update_config({panes.TEMPLATES: {'Atlas': raw}})
        self.assertTrue(gallery.manage('rename', 'Atlas', 'Sky'))
        self.assertTrue(gallery.manage('copy', 'Sky', 'Cloud'))
        self.assertTrue(gallery.manage('up', 'Cloud'))
        self.assertEqual(list(gallery.catalog()), ['Cloud', 'Sky'])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'panes.json'
            self.assertTrue(gallery.transfer(path, False))
            self.assertNotIn('command', path.read_text())
            self.assertTrue(gallery.transfer(path, True))
            self.assertEqual(list(gallery.catalog()), ['Cloud', 'Sky', 'Cloud (2)', 'Sky (2)'])
            path.write_text(json.dumps(dict(format='pane-layouts-v1', templates={'Bad': {}})))
            with self.assertRaises(ValueError):
                gallery.transfer(path, True)
        w.shortcut_actions['pane_favorite1'].trigger()
        self.assertEqual(w.tab_widget.widget(0).orientation(), Qt.Orientation.Vertical)
        dialog = gallery.Gallery(w)
        dialog.show()
        self.app.processEvents()
        self.assertEqual(dialog.listing.count(), 8)
        self.assertTrue(dialog.listing.item(1).text().startswith('✓'))
        dialog.listing.itemEntered.emit(dialog.listing.item(2))
        self.assertIn('2', dialog.info.text())
        self.assertFalse(dialog.picture.pixmap().isNull())
        self.assertEqual(len(dialog.findChildren(QListWidget)), 2)
        dialog.reject()
        self.assertEqual(w.tab_terminals[0], [a, b])

    def test_drag_divider_snap_bypass_and_lock(self):
        from PyQt6.QtCore import QEvent, QPointF
        from PyQt6.QtGui import QMouseEvent
        from PyQt6.QtWidgets import QMenu
        import pane_layout as panes
        w = self.new_window()
        a, b = self.split_pair(w)
        root = w.tab_widget.widget(0)
        handle = root.handle(1)
        root.setSizes([400, 600])
        initial = root.sizes()
        target = round(sum(initial)/3)

        def drag(mod):
            pos = handle.rect().center()
            start = handle.mapToGlobal(pos)
            QTest.mousePress(handle, Qt.MouseButton.LeftButton, mod, pos)
            point = start + QPoint(target+4-initial[0], 0)
            event = QMouseEvent(QEvent.Type.MouseMove, QPointF(handle.mapFromGlobal(point)),
                                QPointF(point), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, mod)
            self.app.sendEvent(handle, event)
            QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, mod)

        drag(Qt.KeyboardModifier.NoModifier)
        self.assertEqual(root.sizes()[0], target)
        w._layout_key_undo()
        self.assertEqual(root.sizes(), initial)
        drag(Qt.KeyboardModifier.AltModifier)
        self.assertEqual(root.sizes()[0], target+4)
        menu = QMenu(w)
        panes.add_lock(menu, root)
        menu.actions()[0].trigger()
        before = root.sizes()
        drag(Qt.KeyboardModifier.NoModifier)
        self.double_click(handle)
        w._spring_expand_child(root, a)
        self.assertEqual(root.sizes(), before)
        menu.actions()[0].trigger()
        self.assertFalse(panes.locked(root))

    def test_same_direction_and_center_swap(self):
        w = self.new_window()
        a, b = self.split_pair(w)
        with patch.object(QApplication, 'topLevelAt', return_value=w):
            for x, y in ((.77, .2), (.12, .5), (.5, .1), (.55, .8)):
                pos = a.mapToGlobal(QPoint(round(x*a.width()), round(y*a.height())))
                self.assertEqual(w._pane_drop_hit_at(pos, b), w._tab_drop_hit_at(pos))
            center = a.mapToGlobal(a.rect().center())
            self.assertEqual(w._pane_drop_hit_at(center, b), (w, 'swap', a))
            with patch.object(QCursor, 'pos', return_value=center), patch.object(
                    QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton) as buttons:
                w._start_layout_drag(0, b)
                w._pane_drag_timer.timeout.emit()
                self.assertTrue(self.app._active_layout_drag['swap'])
                buttons.return_value = Qt.MouseButton.NoButton
                w._pane_drag_timer.timeout.emit()
        self.assertIs(w.tab_widget.widget(0).widget(0), b)

    def test_balance_nested_and_size_warning(self):
        import pane_layout as panes
        w = self.new_window()
        with patch.object(w, '_start_split_process'):
            panes.apply(w, panes.preset('main_side', 1))
        self.app.processEvents()
        root = w.tab_widget.widget(0)
        child = root.widget(1)
        child.setSizes([100, 350])
        original = root.sizes(), child.sizes()
        panes.balance(child)
        self.assertEqual(root.sizes(), original[0])
        self.assertLessEqual(abs(child.sizes()[0]-child.sizes()[1]), 1)
        panes.balance(root, True)
        self.assertLessEqual(abs(root.sizes()[0]-root.sizes()[1]), 1)
        w._layout_key_undo()
        w._layout_key_undo()
        self.assertEqual((root.sizes(), child.sizes()), original)
        zone = child.widget(0), Qt.Orientation.Horizontal, True
        self.assertIn('⚠', drag_feedback.capacity(w, 'pane', zone, .1, root.widget(0)))

    def test_locks_survive_history_and_cold_workspace(self):
        from PyQt6.QtWidgets import QMenu
        import pane_layout as panes
        w = self.new_window()
        self.split_pair(w)
        root = w.tab_widget.widget(0)
        menu = QMenu(w)
        panes.add_lock(menu, root, root.handle(1))
        menu.actions()[1].trigger()
        self.assertEqual(panes.fixed_indices(root), (1,))
        menu.actions()[0].trigger()
        w._layout_key_undo()
        self.assertFalse(panes.locked(root))
        w._layout_key_redo()
        self.assertTrue(panes.locked(root))
        panes.apply(w, panes.preset('vertical', 2))
        self.assertEqual(root.orientation(), Qt.Orientation.Horizontal)
        w._layout_key_swap()
        w._layout_key_undo()
        root = w.tab_widget.widget(0)
        self.assertTrue(panes.locked(root))
        self.assertEqual(panes.fixed_indices(root), (1,))
        saved = next(e for e in w._collect_windows_snapshot() if e['window_id'] == w._workspace_id)
        dst = self.new_window()
        with patch.object(dst, '_start_split_process') as launch:
            dst._restore_tabs_from_snapshot(saved['tabs'], 0)
        launch.assert_not_called()
        new = dst.tab_widget.widget(0)
        self.assertTrue(panes.locked(new))
        self.assertEqual(panes.fixed_indices(new), (1,))
        self.assertEqual(new.count(), 2)
        self.assertTrue(all(not x.has_started() for x in dst.tab_terminals[0]))

    def test_shortcut_binding_follows_renames_not_order(self):
        import app_config
        import pane_gallery as gallery
        import pane_layout as panes
        w = self.new_window()
        self.split_pair(w)
        keys = [panes.PINS, panes.BINDINGS, panes.TEMPLATES]
        config = app_config.read_config()
        self.addCleanup(app_config.update_config, {k: config.get(k) for k in keys})
        app_config.update_config({panes.PINS: [], panes.BINDINGS: {}, panes.TEMPLATES: {
            'Sky': panes.preset('vertical', 2), 'Sea': panes.preset('horizontal', 2)}})
        dialog = gallery.Gallery(w)
        dialog.listing.setCurrentRow(4)
        dialog.pin.click()
        dialog.binding_menu()
        dialog.chooser.actions()[0].trigger()
        self.assertTrue(gallery.manage('down', 'Sky'))
        self.assertTrue(gallery.manage('rename', 'Sky', 'Cloud'))
        self.assertEqual(panes.favorites(app_config.read_config()), ['Cloud'])
        w._layout_key_favorite1()
        self.assertEqual(w.tab_widget.widget(0).orientation(), Qt.Orientation.Vertical)
        self.assertTrue(panes.store(w, 'Cloud', None))
        w._layout_key_favorite1()
        self.assertEqual(w.tab_widget.widget(0).orientation(), Qt.Orientation.Vertical)
        dialog.deleteLater()

    def test_select_history_and_reject_stale_chain(self):
        import layout_undo
        import pane_gallery
        w = self.new_window()
        a, b = self.split_pair(w)
        root = w.tab_widget.widget(0)
        root.setSizes([350, 650])
        original = root.sizes()
        w._layout_key_vertical()
        w._layout_key_horizontal()
        dialog = pane_gallery.Gallery(w)
        item = dialog.log.item(1)
        redo, entry = item.data(Qt.ItemDataRole.UserRole)
        self.assertIn(entry.when, item.text())
        self.assertTrue(layout_undo.restore_to(w, redo, entry))
        self.assertEqual(w.tab_widget.widget(0).sizes(), original)
        self.assertEqual(w.tab_terminals[0], [a, b])
        self.assertTrue(layout_undo.restore_to(w, True, layout_undo.stacks()[1][0]))
        w._add_new_tab()
        self.assertFalse(layout_undo.restore_to(w, False, layout_undo.stacks()[0][-1]))
        self.assertEqual(w.tab_widget.count(), 2)
        dialog.deleteLater()

    def test_detached_position_preview_and_outline_cleanup(self):
        w = self.new_window()
        a, b = self.split_pair(w)
        point = w.screen().availableGeometry().center()
        bounds, rect = w._detach_geometry(w, point)
        card = TabDragPreview('Demo')
        card.set_desktop((bounds, rect))
        self.assertFalse(card.grab().isNull())
        card.deleteLater()
        w._show_tab_drop_hint('pane', (b, Qt.Orientation.Horizontal, False))
        self.assertTrue(w._drop_outline.isVisible())
        w._hide_tab_drop_hint()
        self.assertFalse(w._drop_outline.isVisible())

    def test_group_preview_and_fixed_boundaries(self):
        import pane_layout as panes
        w = self.new_window()
        with patch.object(w, '_start_split_process'):
            panes.apply(w, panes.preset('horizontal', 3))
        self.app.processEvents()
        root = w.tab_widget.widget(0)
        root.setSizes([150, 600, 250])
        panes.set_fixed(root, [1])
        before = root.sizes()[0]
        panes.balance(root, True)
        self.assertEqual(before, root.sizes()[0])
        self.assertLessEqual(abs(root.sizes()[1]-root.sizes()[2]), 1)
        grids = list(drag_feedback.projected_grids(root, 500, 400))
        self.assertEqual(len(grids), 3)
        self.assertLess(grids[0][0], grids[1][0])
        dst = self.new_window()
        text = drag_feedback.capacity(dst, 'split', (Qt.Orientation.Horizontal, False), .5, root)
        self.assertIn('–', text)
        self.assertIn('⚠', text)

    def test_locked_split_rejects_geometry_changes_before_creating_shells(self):
        import pane_layout as panes
        import layout_transfer
        import layout_undo
        w, src = self.new_window(), self.new_window()
        a, b = self.split_pair(w)
        root = w.tab_widget.widget(0)
        root.setSizes([300, 700])
        for page in (False, True):
            root._pane_sizes_locked = page
            panes.set_fixed(root, () if page else (1,))
            before = panes.snapshot(root, workspace=True)
            history = [list(stack) for stack in layout_undo.stacks()]
            hit = w, 'pane', (a, Qt.Orientation.Horizontal, True)
            self.assertEqual(layout_transfer.preview_error(src, 0, None, hit, False), 'pane.unlock_first')
            with patch.object(w, '_create_terminal') as create:
                panes.apply(w, panes.preset('horizontal', 2))
                panes.apply(w, panes.preset('grid', 2))
                w._split_current_tab()
                w._split_vertical_current_terminal()
                self.assertFalse(w._merge_tab_into_split(src, 0, 0, Qt.Orientation.Horizontal))
                self.assertFalse(src._pop_pane_to_tab(w, b))
                self.assertFalse(w._flip_pane_orientation(b))
                create.assert_not_called()
            self.assertEqual(panes.snapshot(root, workspace=True), before)
            self.assertEqual(history, [list(stack) for stack in layout_undo.stacks()])
            self.assertEqual(src.tab_widget.count(), 1)

    def test_weighted_nested_columns_and_locked_boundary(self):
        import pane_layout as panes
        w = self.new_window()
        with patch.object(w, '_start_split_process'):
            panes.apply(w, panes.preset('main_side', 1))
        root = w.tab_widget.widget(0)
        inner = root.widget(1)
        inner.setOrientation(Qt.Orientation.Horizontal)
        self.app.processEvents()
        panes.balance(root, True)
        self.assertLessEqual(abs(root.sizes()[0]-root.sizes()[1]), 1)
        panes.balance(root, by_count=True)
        self.app.processEvents()
        widths = [root.sizes()[0], *inner.sizes()]
        self.assertLessEqual(max(widths)-min(widths), 1)
        w._layout_key_undo()
        self.assertLessEqual(abs(root.sizes()[0]-root.sizes()[1]), 1)
        panes.set_fixed(root, [1])
        old = root.sizes()
        panes.balance(root, by_count=True)
        self.assertEqual(root.sizes(), old)

    def test_history_chain_rollback_and_unavailable_rows(self):
        import layout_undo
        import pane_gallery
        w = self.new_window()
        self.split_pair(w)
        w._layout_key_vertical()
        w._layout_key_horizontal()
        history = layout_undo.stacks()[0]
        selected = history[-2]
        stacks = [list(s) for s in layout_undo.stacks()]
        before = layout_undo.Branch.capture(w.tab_widget.widget(0))
        with patch.object(selected, 'apply_changes', return_value=False):
            self.assertFalse(layout_undo.restore_to(w, False, selected))
        self.assertEqual(layout_undo.Branch.capture(w.tab_widget.widget(0)), before)
        self.assertEqual([list(s) for s in layout_undo.stacks()], stacks)
        real = selected.apply_changes

        def fail_after_mutation():
            self.assertTrue(real())
            raise RuntimeError('Interrupted after rebuilding the tree')

        with patch.object(selected, 'apply_changes', side_effect=fail_after_mutation):
            self.assertFalse(layout_undo.restore_to(w, False, selected))
        self.assertEqual(layout_undo.Branch.capture(w.tab_widget.widget(0)), before)
        self.assertEqual([list(s) for s in layout_undo.stacks()], stacks)
        w._add_new_tab()
        dialog = pane_gallery.Gallery(w)
        self.assertFalse(dialog.log.item(0).flags() & Qt.ItemFlag.ItemIsEnabled)
        self.assertTrue(dialog.log.item(0).toolTip())
        dialog.deleteLater()

    def test_workspace_preferences_follow_visual_panes_after_swap_and_split(self):
        import pane_layout as panes
        w = self.new_window()
        a, b = self.split_pair(w)
        a.set_split_label('Lake')
        b.set_split_label('Hill')
        b.set_output_marker_enabled(False)
        b.set_independent_font_size(True)
        b.apply_font_size(19)
        b.set_mouse_click_forward_enabled(not w._mouse_click_forward_enabled)

        def preferences(term):
            return (term.get_split_label(), term.output_marker_enabled,
                    term.term_font.pointSize() if term.independent_font_size else None,
                    term._mouse_click_forward_enabled)

        def check_restore():
            terms = list(panes.workspace_panes(w.tab_widget.widget(0)))
            # Save with the muted pane active, even when it isn't the first slot.
            w.active_terminal = b
            entry = next(e for e in w._collect_windows_snapshot() if e['window_id'] == w._workspace_id)
            dst = self.new_window()
            dst._restore_tabs_from_snapshot(entry['tabs'], 0)
            result = list(panes.workspace_panes(dst.tab_widget.widget(0)))
            self.assertEqual(list(map(preferences, result)), list(map(preferences, terms)))
            self.assertFalse(any(term.has_started() for term in result))

        check_restore()
        w.activateWindow()
        b.setFocus()
        self.app.processEvents()
        w._layout_key_swap()
        self.assertIs(next(panes.workspace_panes(w.tab_widget.widget(0))), b)
        with patch.object(w, '_start_split_process'):
            w._split_vertical_current_terminal()
        c = next(term for term in w.tab_terminals[0] if term not in (a, b))
        c.set_split_label('Forest')
        c.set_independent_font_size(True)
        c.apply_font_size(23)
        check_restore()

    def test_workspace_legacy_split_preferences_apply_only_to_first_slot(self):
        import pane_layout as panes
        w = self.new_window()
        default = w._mouse_click_forward_enabled
        entry = dict(pane_geometry=dict(vertical=True, sizes=[1, 1], children=[None, None]),
                     pane_details=[dict(label='Lake'), dict(label='Hill')],
                     output_marker_enabled=False, terminal_font_size_override=17,
                     mouse_click_forward_enabled=not default)
        w._restore_tabs_from_snapshot([entry], 0)
        first, second = panes.workspace_panes(w.tab_widget.widget(0))
        self.assertFalse(first.output_marker_enabled)
        self.assertTrue(first.independent_font_size)
        self.assertEqual(first.term_font.pointSize(), 17)
        self.assertEqual(first._mouse_click_forward_enabled, not default)
        self.assertTrue(second.output_marker_enabled)
        self.assertFalse(second.independent_font_size)
        self.assertEqual(second._mouse_click_forward_enabled, default)

    def test_workspace_restores_per_pane_details_without_running(self):
        import tempfile
        import pane_layout as panes
        w = self.new_window()
        a, b = self.split_pair(w)
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            for term, folder, title in ((a, first, 'Sky'), (b, second, 'Lake')):
                term.set_working_dir(folder)
                term.set_split_label(title)
            w._layout_key_swap()
            entry = next(e for e in w._collect_windows_snapshot() if e['window_id'] == w._workspace_id)
            self.assertNotIn(first, str(entry['tabs'][0]['pane_geometry']))
            dst = self.new_window()
            dst._restore_tabs_from_snapshot(entry['tabs'], 0)
            result = list(panes.workspace_panes(dst.tab_widget.widget(0)))
            self.assertEqual([(p._working_dir, p.get_split_label()) for p in result],
                             [(second, 'Lake'), (first, 'Sky')])
            self.assertFalse(any(p.has_started() for p in result))
            dst.active_terminal = result[0]
            with patch('main_window.confirm_preset_run', return_value=True), patch.object(
                    result[0], 'start_process') as start:
                dst._start_session()
                self.assertEqual(start.call_args.kwargs['cwd'], second)
            dst.active_terminal = result[1]
            result[1].setFocus()
            with patch.object(dst, '_start_split_process') as split:
                dst._split_current_tab()
                self.assertEqual(split.call_args.args[-1], first)
            self.assertTrue(dst._pop_pane_to_tab(dst, result[0]))
            self.assertEqual(dst.tab_cwds[dst._find_tab_of_terminal_widget(result[0])], second)

    def test_directional_focus_without_outline_or_header_tint_and_hover_grip(self):
        import pane_layout as panes
        w = self.new_window()
        # Test fixed geometry independently of Spring's focus animation.
        w._spring_mode_enabled = False
        with patch.object(w, '_start_split_process'):
            panes.apply(w, panes.preset('main_side', 1))
        w.activateWindow()
        a, b, c = w.tab_terminals[0]
        a.setFocus()
        self.app.processEvents()
        root = w.tab_widget.widget(0)
        for group in (root, root.widget(1)):
            handle = group.handle(1)
            sizes = group.sizes()
            handle.hover_grip(True)
            self.assertGreaterEqual(min(handle.width(), handle.height()), 10)
            self.assertEqual(group.sizes(), sizes)
            handle.hover_grip(False)
            self.assertEqual(group.sizes(), sizes)
        mods = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
        before = panes.snapshot(root)
        for src, key, dest in ((a, Qt.Key.Key_Right, b), (b, Qt.Key.Key_Down, c),
                               (c, Qt.Key.Key_Up, b), (b, Qt.Key.Key_Left, a)):
            QTest.keyClick(src, key, mods)
            self.app.processEvents()
            self.assertIs(w.active_terminal, dest)
            self.assertTrue(dest.hasFocus())
        self.assertEqual(before, panes.snapshot(root))
        self.assertTrue(a._pane_handle_visible)
        for term in (a, b, c):
            image = term.grab().toImage()
            middle = image.height() // 2
            background = image.pixelColor(2, middle)
            self.assertEqual(image.pixelColor(0, middle), background)
            self.assertEqual(image.pixelColor(image.width() // 2, 4), background)

    def test_directional_focus_expands_narrow_pane_with_spring(self):
        import pane_layout as panes
        w = self.new_window()
        w._spring_mode_enabled = True
        with patch.object(w, '_start_split_process'):
            panes.apply(w, panes.preset('main_side', 1))
        w.activateWindow()
        a, b, _ = w.tab_terminals[0]
        a.setFocus()
        self.wait_for_cleanup(lambda: a.hasFocus() and not w._layout_drop_guard.isActive())
        root = w.tab_widget.widget(0)
        before = root.sizes()
        self.assertLess(before[1], before[0])
        QTest.keyClick(a, Qt.Key.Key_Right, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        self.wait_for_cleanup(lambda: b.hasFocus() and root.sizes()[1] > root.sizes()[0])
        self.assertIs(w.active_terminal, b)
        self.assertGreater(root.sizes()[1], before[1])

    def test_preflight_rejects_later_recording_conflict(self):
        import layout_undo
        src, dst = self.new_window(), self.new_window()
        a, b = self.split_pair(src)
        self.split_pair(dst)
        undo = self.drop(src, 0, (dst, 'page', None), b)
        dst.tab_widget.setCurrentIndex(0)
        dst._layout_key_vertical()
        latest = layout_undo.stacks()[0][-1]
        with patch.object(src, '_recording_terminal', a), patch.object(dst, '_recording_terminal', b):
            self.assertIsNone(layout_undo.history_error(dst, [latest]))
            self.assertEqual(layout_undo.history_error(dst, [latest, undo]), 'tab.record_conflict')
            self.assertFalse(layout_undo.restore_to(dst, False, undo))
            self.assertIs(b._owner_window, dst)
            self.assertEqual(dst.tab_widget.widget(0).orientation(), Qt.Orientation.Vertical)

    def test_space_advice_for_narrow_short_and_tiny_panes(self):
        from i18n import t
        self.assertIn(t('pane.try_stack'), drag_feedback.space_hint([(32, 16)], True))
        self.assertIn(t('pane.try_side'), drag_feedback.space_hint([(60, 6)], False))
        self.assertIn(t('pane.try_tab'), drag_feedback.space_hint([(30, 6)], True))
        self.assertFalse(drag_feedback.space_hint([(40, 8)], True))
