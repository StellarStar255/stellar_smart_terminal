# -*- coding: utf-8 -*-
"""回归（2026-09 审查 B）：「确认退出只弹一次」必须只对整批退出生效。

以前 _quit_confirmed_at 是进程级时间戳：任一窗口确认后 2 秒内，用户手动
去关另一个有进程在跑的窗口，也被当成"已确认"直接杀掉——没有任何提示。
现在只有 Cmd+Q / Dock Quit（QEvent.Quit → closeAllWindows）这一条同步
调用链里的窗口才复用确认。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_quit_batch_vs_manual_2026_09_win.py -v
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QEvent
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

from _qt_quit_reset_2026_09_win import dispose_windows


class TestQuitBatchVsManual(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        import main_window
        cls.mw = main_window

    def setUp(self):
        self.mw.MainWindow._quit_confirmed_at = 0.0
        self.prompts = []

    def _fake_box(self, reply):
        prompts = self.prompts

        def fake_confirm(self_, message):
            prompts.append(self_)
            return reply == QMessageBox.StandardButton.Yes
        return fake_confirm

    def _make_windows(self, n):
        wins = [self.mw.MainWindow() for _ in range(n)]
        for w in wins:
            w.show()
        self.app.processEvents()
        return wins

    def _native_close(self, window):
        # A close delivered to the QWindow becomes a spontaneous QWidget
        # close, unlike window.close() or a QCloseEvent sent to the widget.
        event = QCloseEvent()
        QApplication.sendEvent(window.windowHandle(), event)
        self.assertFalse(event.isAccepted())

    def test_linux_dock_quit_collects_requests_before_modal_confirmation(self):
        from PyQt6 import sip
        from PyQt6.QtCore import QTimer
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QDialog
        wins = self._make_windows(3)

        def confirm(window, message):
            self.prompts.append(window)
            self.assertTrue(self.mw.MainWindow._batch_closing)
            dialog = QDialog(window)
            QTimer.singleShot(10, dialog.accept)
            return dialog.exec() == 1

        try:
            with mock.patch.object(self.mw, 'sys', platform='linux'), \
                 mock.patch.object(self.mw.TerminalWidget, 'is_running', return_value=True), \
                 mock.patch.object(self.mw.MainWindow, '_confirm_window_close', confirm):
                for win in wins:
                    self._native_close(win)
                self.assertFalse(self.prompts)
                QTest.qWait(250)
                self.assertEqual(len(self.prompts), 1)
                self.assertTrue(all(sip.isdeleted(w) or w._closing_in_progress for w in wins))
                self.assertFalse(self.mw.MainWindow._batch_closing)
        finally:
            dispose_windows(self.app, wins)

    def test_linux_dock_subset_and_duplicate_do_not_close_other_windows(self):
        wins = self._make_windows(3)
        try:
            with mock.patch.object(self.mw, 'sys', platform='linux'), \
                 mock.patch.object(self.mw.TerminalWidget, 'is_running', return_value=True), \
                 mock.patch.object(self.mw.MainWindow, '_confirm_window_close',
                                   self._fake_box(QMessageBox.StandardButton.Yes)):
                for win in (wins[0], wins[0], wins[1]):
                    self._native_close(win)
                self.mw.MainWindow._drain_native_closes()
                self.assertEqual(self.prompts, wins[:2])
                self.assertFalse(wins[2]._closing_in_progress)
        finally:
            dispose_windows(self.app, wins)

    def test_linux_dock_cancel_preserves_idle_window_and_retry_checks_editor(self):
        import time
        idle, busy = wins = self._make_windows(2)
        try:
            with mock.patch.object(self.mw, 'sys', platform='linux'), \
                 mock.patch.object(idle, '_has_active_terminals_for_close', return_value=False), \
                 mock.patch.object(busy, '_has_active_terminals_for_close', return_value=True), \
                 mock.patch.object(self.mw.MainWindow, '_confirm_window_close',
                                   self._fake_box(QMessageBox.StandardButton.Cancel)):
                self.mw.MainWindow._quit_confirmed_at = time.monotonic()
                for win in wins:
                    self._native_close(win)
                self.mw.MainWindow._drain_native_closes()
                self.assertEqual(self.prompts, [busy])
                self.assertFalse(any(w._closing_in_progress for w in wins))
                with mock.patch.object(busy, 'editor_area') as editor:
                    editor.prompt_save_all.return_value = False
                    for win in wins:
                        self._native_close(win)
                    self.mw.MainWindow._drain_native_closes()
                    editor.prompt_save_all.assert_called_once()
                    self.assertFalse(any(w._closing_in_progress for w in wins))
        finally:
            dispose_windows(self.app, wins)

    def test_manual_close_right_after_confirm_prompts_again(self):
        a, b = self._make_windows(2)
        try:
            with mock.patch.object(self.mw.TerminalWidget, 'is_running', return_value=True), \
                 mock.patch.object(self.mw.MainWindow, '_confirm_window_close',
                                   self._fake_box(QMessageBox.StandardButton.Yes)):
                QApplication.sendEvent(a, QCloseEvent())
                self.assertEqual(len(self.prompts), 1)
                self.assertTrue(a._closing_in_progress)
                # 1 秒内手动关 B：不是整批退出，必须再问一次
                QApplication.sendEvent(b, QCloseEvent())
                self.assertEqual(len(self.prompts), 2)
                self.assertTrue(b._closing_in_progress)
        finally:
            dispose_windows(self.app, [a, b])

    def test_quit_event_batch_prompts_once(self):
        wins = self._make_windows(3)
        try:
            with mock.patch.object(self.mw.TerminalWidget, 'is_running', return_value=True), \
                 mock.patch.object(self.mw.MainWindow, '_confirm_window_close',
                                   self._fake_box(QMessageBox.StandardButton.Yes)):
                # Cmd+Q / Dock Quit：Qt 给 app 发 Quit，QApplication::event 里
                # 同步 closeAllWindows()
                QApplication.sendEvent(self.app, QEvent(QEvent.Type.Quit))
            self.assertEqual(len(self.prompts), 1)
            for w in wins:
                self.assertTrue(w._closing_in_progress)
            # 整批结束后标志必须已清
            self.assertFalse(self.mw.MainWindow._batch_closing)
        finally:
            dispose_windows(self.app, wins)


if __name__ == '__main__':
    unittest.main()
