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

    def test_branch_row_expands_without_extra_labels(self):
        from git_widget import GitHeaderWidget
        from i18n import t
        header = GitHeaderWidget()
        self.addCleanup(header.deleteLater)
        header.show()
        selector = header.branch_combo
        self.assertEqual(header.layout().count(), 4)
        self.assertEqual(selector.toolTip(), t('git.switch_branch'))
        self.assertEqual(selector.accessibleName(), selector.toolTip())
        widths = []
        for width in (285, 800, 285):
            header.resize(width, header.sizeHint().height())
            self.app.processEvents()
            widths.append(selector.width())
            for button in (header.refresh_btn, header.stash_btn, header.settings_btn):
                self.assertEqual(button.y(), selector.y())
                self.assertEqual(button.height(), selector.height())
        self.assertEqual(widths[0], widths[2])
        self.assertEqual(widths[1] - widths[0], 800 - 285)

    def test_refresh_preserves_filtered_selection_but_cancels_changed_refs(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from git_manager import GitBranch
        from git_widget import GitHeaderWidget

        header = GitHeaderWidget()
        self.addCleanup(header.close)
        selector = header.branch_combo
        self.addCleanup(selector.hidePopup)
        branches = [GitBranch('main', True, False), GitBranch('notes', False, False)]
        switches = []
        header.ref_changed.connect(lambda *ref: switches.append(ref))
        header.update_branches(branches, 'main', ['notes'])
        header.show()
        QTest.qWait(40)
        selector.showPopup()
        QTest.keyClicks(selector._search, 'notes')
        QTest.keyClick(selector._search, Qt.Key.Key_Down)
        for _ in range(3):
            header.update_branches(branches, ('local', 'main'), ['notes'])
            self.assertEqual(selector._search.text(), 'notes')
            self.assertEqual(selector.picker.currentIndex().data(Qt.ItemDataRole.UserRole),
                             ('tag', 'notes'))
        QTest.keyClick(selector._search, Qt.Key.Key_Return)
        self.assertEqual(switches, [('tag', 'notes')])
        self.assertEqual(selector.currentText(), 'main')

        selector.showPopup()
        QTest.keyClicks(selector._search, 'notes')
        header.update_branches(branches[:1], 'main', ['notes'])
        self.assertFalse(selector.picker.isVisible())
        self.assertEqual(switches, [('tag', 'notes')])
        selector.showPopup()
        header.update_branches([], ('unknown', ''))
        self.assertFalse(selector.picker.isVisible())
        self.assertEqual(selector.count(), 0)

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
