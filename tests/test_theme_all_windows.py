"""换主题必须作用于所有 MainWindow 窗口，而不是只换当前窗口。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_theme_all_windows.py -v

回归：_on_theme_changed 以前只在当前窗口调 _apply_theme；主题是全局配置
（config 只存一份 'theme'），其他窗口停在旧主题上直到重启。
图标蒙版开关（Tint）同属主题组、同为全局配置，一并联动。
"""
import os
import sys
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestThemeAppliesToAllWindows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        # A previously saved toolbar may hide the controls used by the hover test.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = patch('app_config.get_config_path', return_value=Path(directory.name) / 'config.json')
        config.start()
        self.addCleanup(config.stop)

    def _make_windows(self, n=2):
        import main_window
        wins = []
        for i in range(n):
            w = main_window.MainWindow()
            w.setWindowTitle(f'THEME_ALL_{i}')
            w.show()
            wins.append(w)
        self.app.processEvents()
        return wins

    def _teardown(self, wins):
        from PyQt6.QtCore import QEvent
        for w in wins:
            w.close()
            w.deleteLater()
        for _ in range(5):
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()

    def test_saved_graphite_theme_restores_under_its_new_name(self):
        from i18n import t

        with patch('app_config.read_config', return_value={'theme': 'VS Code 深色'}):
            wins = self._make_windows(1)
        try:
            window = wins[0]
            self.assertEqual(window.current_theme, '石墨灰')
            self.assertEqual(window.theme_combo.currentData(), '石墨灰')
            self.assertEqual(window.theme_combo.currentText(), t('theme.石墨灰'))
            self.assertEqual(window.theme_combo.findData('VS Code 深色'), -1)
        finally:
            self._teardown(wins)

    def test_theme_combo_change_updates_other_windows(self):
        wins = self._make_windows(2)
        try:
            a, b = wins
            keys = [a.theme_combo.itemData(i) for i in range(a.theme_combo.count())]
            target = next(k for k in keys if k != a.current_theme)
            # 两窗口起始主题一致，且都不是目标主题
            b.theme_combo.blockSignals(True)
            b.theme_combo.setCurrentIndex(b.theme_combo.findData(a.current_theme))
            b.theme_combo.blockSignals(False)
            b.current_theme = a.current_theme
            self.assertNotEqual(b.current_theme, target)

            a.theme_combo.setCurrentIndex(a.theme_combo.findData(target))
            from appearance_helpers import wait_for_appearance
            wait_for_appearance(b)

            self.assertEqual(a.current_theme, target)
            self.assertEqual(b.current_theme, target,
                             "换主题只作用于当前窗口，其他窗口没跟上")
            self.assertEqual(b.theme_combo.currentData(), target,
                             "其他窗口的主题下拉框没有对齐")
            # 样式表确实按目标主题重写了（拿最外层背景色做证据）
            bg = a.THEMES[target]['bg_darkest']
            self.assertIn(bg, b.styleSheet())
        finally:
            self._teardown(wins)

    def test_graphite_workbench_surfaces_and_git_inputs(self):
        from PyQt6.QtGui import QColor
        from git_widget import GitHeaderWidget
        from themes import THEMES

        wins = self._make_windows(1)
        try:
            window = wins[0]
            window._apply_theme('石墨灰')
            panel = window._ensure_git_panel()
            header = panel.findChild(GitHeaderWidget)
            for name in ('石墨灰', '浅色', '石墨灰'):
                window._apply_theme(name)
                self.app.processEvents()
                theme = THEMES[name]
                path = window.working_dir_combo.lineEdit()
                self.assertEqual(path.palette().base().color().name(),
                                 theme.get('input_bg', theme['bg_dark']))
                for field in (window.command_palette.line_edit, header.branch_combo,
                              panel.commit_widget.message_input):
                    field.ensurePolished()
                    self.assertEqual(field.palette().base().color().name(),
                                     theme.get('input_bg', theme['bg_medium']))
                if name == '石墨灰':
                    levels = [QColor(theme[key]).lightness() for key in
                              ('terminal_bg', 'bg_dark', 'bg_medium', 'input_bg')]
                    self.assertGreaterEqual(levels[0], 30)
                    for low, high in zip(levels, levels[1:]):
                        self.assertGreaterEqual(high - low, 6)
        finally:
            self._teardown(wins)

    def test_graphite_start_contrast_and_disabled_state(self):
        from PyQt6.QtGui import QColor
        from themes import THEMES

        def brightness(color):
            rgb = QColor(color).getRgbF()[:3]
            linear = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in rgb]
            return sum(c * weight for c, weight in zip(linear, (.2126, .7152, .0722)))

        wins = self._make_windows(1)
        try:
            window = wins[0]
            button = window.start_btn
            window.current_theme = '石墨灰'
            window._apply_theme(window.current_theme)
            theme = THEMES[window.current_theme]
            push = window._ensure_git_panel().commit_widget.push_btn
            push.ensurePolished()
            self.assertEqual(push.palette().button().color().name(), theme['toolbar_start'])
            green = QColor(theme['toolbar_start'])
            self.assertLess(brightness(green), brightness('#22c55e'))
            self.assertLess(abs(green.hue() - QColor('#22c55e').hue()), 6)
            for name in ('石墨灰', '浅色', '石墨灰'):
                window._apply_theme(name)
                self.app.processEvents()
                if name == '浅色':
                    for control in (button, push):
                        self.assertNotEqual(control.palette().button().color().name(), theme['toolbar_start'])
                    continue
                for enabled, key in [(True, 'toolbar_start'), (False, 'bg_lighter'), (True, 'toolbar_start')]:
                    for control in (button, push):
                        control.setEnabled(enabled)
                        control.ensurePolished()
                        self.app.processEvents()
                        self.assertEqual(control.palette().button().color().name(), theme[key])
                for control in (button, push):
                    self.assertEqual(control.palette().buttonText().color().name(), '#ffffff')
                    self.assertEqual(control.font().weight(), 600)
                for fill in ('toolbar_start', 'toolbar_start_hover', 'toolbar_start_pressed'):
                    self.assertGreaterEqual(1.05 / (brightness(theme[fill]) + .05), 3)
        finally:
            self._teardown(wins)

    def test_graphite_preserves_original_toolbar_fills_and_readable_labels(self):
        from themes import THEMES

        wins = self._make_windows(1)
        try:
            window = wins[0]
            for name in ('石墨灰', '浅色', '石墨灰'):
                window._apply_theme(name)
                self.app.processEvents()
                if name == '浅色':
                    continue
                for attr, color in {
                    'explorer_toggle_btn': '#22c55e', 'git_toggle_btn': '#f97316',
                    'remote_toggle_btn': '#38bdf8', 'vscode_open_btn': '#007acc',
                    'cursor_open_btn': '#7c3aed', 'split_btn': '#5a4d7a',
                    'split_v_btn': '#4d5a7a', 'close_split_btn': '#8b5a3a',
                    'close_tab_btn': '#8b3a3a', 'history_btn': '#4a4360',
                }.items():
                    button = getattr(window, attr)
                    button.setEnabled(True)
                    if button.isCheckable():
                        button.setChecked(False)
                    self.assertEqual(button.palette().button().color().name(), color, attr)
                for attr in ('gui_font_label', 'lang_label', 'opacity_label', 'preset_label',
                             'theme_label', 'dir_label', 'window_nav_checkbox', 'icon_tint_checkbox'):
                    label = getattr(window, attr)
                    self.assertEqual(label.palette().color(label.foregroundRole()).name(),
                                     THEMES[name]['toolbar_label'], attr)
        finally:
            self._teardown(wins)

    def test_icon_tint_change_updates_other_windows(self):
        wins = self._make_windows(2)
        try:
            a, b = wins
            start = a._use_icon_tint
            b._use_icon_tint = start
            b.icon_tint_checkbox.blockSignals(True)
            b.icon_tint_checkbox.setChecked(start)
            b.icon_tint_checkbox.blockSignals(False)

            a.icon_tint_checkbox.setChecked(not start)
            self.app.processEvents()

            self.assertEqual(a._use_icon_tint, not start)
            self.assertEqual(b._use_icon_tint, not start,
                             "Tint 开关只作用于当前窗口，其他窗口没跟上")
            self.assertEqual(b.icon_tint_checkbox.isChecked(), not start)
        finally:
            self._teardown(wins)

    def test_toolbar_buttons_change_fill_on_hover_and_restore_on_leave(self):
        from PyQt6.QtGui import QCursor
        from PyQt6.QtTest import QTest

        wins = self._make_windows(1)
        window = wins[0]
        original_cursor = QCursor.pos()

        def move_to(widget):
            # Cocoa can coalesce moves while the toolbar is reflowing.
            for attempt in range(4):
                center = widget.rect().center()
                center.setX(center.x() + attempt % 2)
                QCursor.setPos(widget.mapToGlobal(center))
                QTest.mouseMove(widget, center)
                for _ in range(10):
                    if widget.underMouse():
                        return
                    QTest.qWait(10)
            self.assertTrue(widget.underMouse())

        def fill(button):
            image = button.grab().toImage()
            return image.pixelColor(image.width() // 2, round(4 * image.devicePixelRatio())).name()

        try:
            window._set_phone_button_visible(True)
            window.pin_row2_checkbox.setChecked(True)
            if self.app.platformName() == "cocoa":
                # Keep pinned application windows from intercepting the real cursor.
                from PyQt6.QtCore import Qt
                window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
                window.show()
            window.raise_()
            window.activateWindow()
            if self.app.platformName() == 'cocoa':
                from AppKit import NSApplication
                NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            self.assertTrue(QTest.qWaitForWindowActive(window))
            for theme in ('暗夜紫', '浅色', '石墨灰'):
                window._apply_theme(theme)
                self.app.processEvents()
                self.assertTrue(window.preset_switch_btn.isVisible())
                for button in (window.phone_btn, window.manage_preset_btn, window.explorer_toggle_btn,
                               window.git_toggle_btn, window.remote_toggle_btn, window.log_toggle_btn):
                    for checked in ((False, True) if button.isCheckable() else (False,)):
                        with self.subTest(theme=theme, button=button.text(), checked=checked):
                            self.assertTrue(button.isVisible())
                            button.setChecked(checked)
                            move_to(window.preset_switch_btn)
                            idle = fill(button)
                            move_to(button)
                            self.assertNotEqual(fill(button), idle)
                            move_to(window.preset_switch_btn)
                            self.assertEqual(fill(button), idle)
        finally:
            QCursor.setPos(original_cursor)
            self._teardown(wins)


if __name__ == '__main__':
    unittest.main()
