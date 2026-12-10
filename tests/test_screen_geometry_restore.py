"""窗口几何恢复要认所有显示器，不只主屏。

以前浮动导航窗 / 主窗口恢复几何时只拿 primaryScreen 的尺寸判"在不在屏幕内"，
放在左侧副屏（x 为负）或右侧副屏（x 大于主屏宽）的窗口每次启动都被拉回主屏。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_screen_geometry_restore.py -q
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QRect, QEvent, Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402


class _FakeScreen:
    def __init__(self, rect, bounds=None):
        self._rect = rect
        self._bounds = bounds if bounds is not None else rect

    def availableGeometry(self):
        return self._rect

    def geometry(self):
        return self._bounds


PRIMARY = _FakeScreen(QRect(0, 0, 1512, 950))
LEFT = _FakeScreen(QRect(-2560, -300, 2560, 1440))


def _screens(*screens):
    return mock.patch.object(QApplication, 'screens', staticmethod(lambda: list(screens)))


class RectVisibleHelper(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_rect_on_secondary_screen_counts_as_visible(self):
        from utils import rect_visible_on_any_screen
        with _screens(PRIMARY, LEFT):
            self.assertTrue(rect_visible_on_any_screen(-1500, 100, 400, 300))
            self.assertTrue(rect_visible_on_any_screen(100, 100, 400, 300))

    def test_rect_needs_real_overlap(self):
        from utils import rect_visible_on_any_screen
        with _screens(PRIMARY):
            # 左侧副屏不存在：整个在负坐标区 → 不可见
            self.assertFalse(rect_visible_on_any_screen(-1500, 100, 400, 300))
            # 只露 10px 的窄条也算不可见（用户根本抓不到它）
            self.assertFalse(rect_visible_on_any_screen(-390, 100, 400, 300))
            self.assertFalse(rect_visible_on_any_screen(100, 940, 400, 300))
            # 露出 40x40 以上就算可见
            self.assertTrue(rect_visible_on_any_screen(-350, 100, 400, 300))


class NavigatorGeometryRestore(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _nav(self, geo, *screens):
        import main_window  # noqa: F401 — 先于 window_navigator 导入，打破循环 import
        import window_navigator
        with mock.patch.object(window_navigator.app_config, 'read_config',
                               return_value={'navigator_geometry': list(geo)}), \
                _screens(*screens):
            nav = window_navigator.WindowNavigatorPanel()
        self.addCleanup(nav.deleteLater)
        return nav

    def test_secondary_screen_geometry_is_restored(self):
        nav = self._nav([-1500, 100, 400, 300], PRIMARY, LEFT)
        g = nav.geometry()
        self.assertEqual((g.x(), g.y(), g.width(), g.height()), (-1500, 100, 400, 300))

    def test_offscreen_geometry_is_not_restored(self):
        nav = self._nav([-1500, 100, 400, 300], PRIMARY)
        self.assertNotEqual(nav.geometry().x(), -1500)
        self.assertEqual((nav.width(), nav.height()), (400, 300))

    def test_geometry_extending_past_screen_is_brought_into_work_area(self):
        nav = self._nav([1300, 800, 400, 300], PRIMARY)
        self.assertEqual(nav.geometry(), QRect(1112, 650, 400, 300))

    def test_frame_in_reserved_screen_margin_keeps_its_size(self):
        screen = _FakeScreen(QRect(66, 40, 1450, 900), QRect(0, 0, 1516, 960))
        nav = self._nav([53, 32, 333, 390], screen)
        self.assertEqual(nav.geometry(), QRect(66, 40, 333, 390))

    def test_oversized_geometry_is_limited_to_work_area(self):
        nav = self._nav([100, 100, 10**30, 10**30], PRIMARY)
        self.assertEqual(nav.geometry(), PRIMARY.availableGeometry())

    def test_wayland_restores_size_and_saves_a_screen_anchor(self):
        area = self.app.primaryScreen().availableGeometry()
        geo = [area.left() + 40, area.top() + 40, 290, 333]
        with mock.patch.object(QApplication, 'platformName', return_value='wayland'):
            nav = self._nav(geo, self.app.primaryScreen())
            self.assertEqual((nav.width(), nav.height()), (290, 333))
            self.assertFalse(nav.testAttribute(Qt.WidgetAttribute.WA_Moved))
            nav.move(-100, -100)
            with mock.patch('app_config.update_config') as save:
                nav._save_navigator_config()
                self.assertEqual(save.call_args.args[0]['navigator_geometry'],
                                 [area.left(), area.top(), 290, 333])

    def test_waiting_in_background_before_first_show_preserves_size(self):
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QWidget
        import app_config
        area = self.app.primaryScreen().availableGeometry()
        geo = [area.center().x() - 140, area.center().y() - 100, 290, 333]
        nav = self._nav(geo, self.app.primaryScreen())
        QTest.qWait(100)  # Deliver the native handle's queued initial resize.
        self.assertEqual((nav.width(), nav.height()), tuple(geo[2:]))
        with mock.patch.object(app_config, 'update_config') as save:
            QWidget.setVisible(nav, True)
            QTest.qWait(50)
            nav.close()
            self.assertEqual(save.call_args.args[0]['navigator_geometry'], geo)


class MainWindowGeometryRestore(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _win(self, geo, *screens):
        import app_config
        import main_window
        from PyQt6.QtGui import QCloseEvent
        with mock.patch.object(app_config, 'read_config',
                               return_value={'window_geometry': list(geo)}), \
                _screens(*screens):
            win = main_window.MainWindow()

        def _dispose():
            QApplication.sendEvent(win, QCloseEvent())
            win.deleteLater()
            for _ in range(3):
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.app.processEvents()
        self.addCleanup(_dispose)
        return win

    def test_secondary_screen_geometry_is_restored(self):
        win = self._win([-1500, 100, 900, 600], PRIMARY, LEFT)
        self.assertEqual(win.geometry().x(), -1500)

    def test_offscreen_geometry_is_not_restored(self):
        win = self._win([-1500, 100, 900, 600], PRIMARY)
        self.assertNotEqual(win.geometry().x(), -1500)


if __name__ == '__main__':
    unittest.main()
