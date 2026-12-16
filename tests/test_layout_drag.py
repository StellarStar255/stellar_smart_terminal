"""Exercise drag feedback and final layout without user profiles or live commands."""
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
        QTest.qWait(230)
        self.assertTrue(sip.isdeleted(card))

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
        point = listing.viewport().mapToGlobal(listing.visualItemRect(item).center())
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
