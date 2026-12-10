# -*- coding: utf-8 -*-
"""懒建的 Git 面板必须带着图标出生。

面板改成首次打开才构建后，主窗口只在换主题时才调 apply_theme；头部三个
工具按钮（刷新 / 贮藏 / 设置）的图标只在 apply_theme 里画 → 用户看到三个
空方块（"按键全看不到了"）。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_git_panel_lazy_theme.py -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication


class TestGitPanelLazyTheme(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        import app_config
        # 面板默认隐藏，才走懒建路径
        app_config.update_config({'git_panel_visible': False}, description='test')
        import main_window
        cls.win = main_window.MainWindow()
        cls.win.show()
        cls.app.processEvents()

    @classmethod
    def tearDownClass(cls):
        from PyQt6.QtGui import QCloseEvent
        cls.win._force_closing = True
        QApplication.sendEvent(cls.win, QCloseEvent())
        cls.win.deleteLater()
        cls.app.processEvents()
        del cls.win

    def test_header_buttons_have_icons_right_after_lazy_build(self):
        from git_widget import GitHeaderWidget
        self.assertIsNone(getattr(self.win, 'git_panel', None))
        self.win._toggle_git_panel()
        self.app.processEvents()
        header = self.win.git_panel.findChild(GitHeaderWidget)
        self.assertIsNotNone(header)
        for name in ('refresh_btn', 'stash_btn', 'settings_btn'):
            self.assertFalse(getattr(header, name).icon().isNull(), f"{name} has no icon")

    def test_hidden_title_reappears_when_font_shrinks_at_fixed_width(self):
        from git_widget import GitHeaderWidget
        header = GitHeaderWidget()
        self.addCleanup(header.deleteLater)
        label = header.title_label
        label.setText("Source Control")
        from PyQt6.QtTest import QTest
        label.setStyleSheet("font-size:11px; font-weight:bold")
        header.resize(800, 56)
        header.show()
        QTest.qWait(10)
        # Use the platform's natural small-font width, then hold it fixed.
        header.resize(header.sizeHint().width() + 4, header.height())
        for size, visible in ((32, False), (11, True), (32, False), (11, True)):
            label.setStyleSheet(f"font-size:{size}px; font-weight:bold")
            for _ in range(100):
                QTest.qWait(10)
                if label.isVisible() == visible:
                    break
            self.assertEqual(label.isVisible(), visible,
                             (size, label.font().pixelSize(), label.sizeHint(), header.size()))
            if visible:
                self.assertGreaterEqual(label.width(), label.sizeHint().width())

    def test_branch_combo_filter_handles_qt_events_without_python_popup_attributes(self):
        from PyQt6.QtCore import QEvent, QTimerEvent, Qt
        from PyQt6.QtGui import QKeyEvent
        from PyQt6.QtWidgets import QComboBox
        from git_widget import _BranchComboBox

        # Qt dispatches through the subclass during its native lifecycle, even
        # when the Python-owned popup attributes are unavailable.
        selector = _BranchComboBox.__new__(_BranchComboBox)
        QComboBox.__init__(selector)
        self.addCleanup(selector.deleteLater)
        watched = selector.view().viewport()
        self.assertFalse(selector.eventFilter(watched, QTimerEvent(1)))
        key_event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        self.assertFalse(selector.eventFilter(watched, key_event))
        selector.addItem('main')
        selector.showPopup()
        selector.hidePopup()

    def test_branch_combo_can_hide_after_qt_deletes_menu(self):
        from PyQt6 import sip
        from git_widget import _BranchComboBox

        selector = _BranchComboBox()
        self.addCleanup(selector.deleteLater)
        selector.addItem('main')
        sip.delete(selector._menu)
        selector.showPopup()
        selector.hidePopup()

    def test_standalone_header_has_icons(self):
        from git_widget import GitHeaderWidget
        import themes
        h = GitHeaderWidget(themes.THEMES["午夜黑"])
        for name in ('refresh_btn', 'stash_btn', 'settings_btn'):
            self.assertFalse(getattr(h, name).icon().isNull(), f"{name} has no icon")
        h.deleteLater()


if __name__ == '__main__':
    unittest.main()
