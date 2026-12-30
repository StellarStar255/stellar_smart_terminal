# -*- coding: utf-8 -*-
"""输出规则提醒（Traceback/FAILED 等 → 标签红点+导航提醒）的测试

覆盖：
- 命中默认规则发 alert_matched；ANSI 颜色切碎关键词仍命中
- 跨块切开的模式经尾缓冲拼接命中
- 命中后静默窗口去重；按键解除静默
- 备用屏幕不扫描；开关关闭不扫描
- set_output_alert_rules：非法正则跳过不炸

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_output_alerts.py -v
"""
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PyQt6.QtWidgets import QApplication

from terminal_widget import TerminalWidget

DEFAULTS = [
    r'Traceback \(most recent call last\)',
    r'\bFAILED\b',
]


class TestOutputAlerts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        TerminalWidget.set_output_alert_rules(DEFAULTS, True)
        self.w = TerminalWidget()
        self.hits = []
        self.w.alert_matched.connect(self.hits.append)

    def tearDown(self):
        self.w.cleanup()
        self.w.deleteLater()
        self.app.processEvents()
        TerminalWidget.set_output_alert_rules(DEFAULTS, True)

    def test_basic_match(self):
        self.w._scan_output_alerts("ok\nTraceback (most recent call last)\n")
        self.app.processEvents()
        self.assertEqual(self.hits, [r'Traceback \(most recent call last\)'])

    def test_ansi_split_keyword_matches(self):
        self.w._scan_output_alerts("2 \x1b[31mFAIL\x1b[0mED tests/x.py\n")
        self.app.processEvents()
        self.assertEqual(len(self.hits), 1)

    def test_cross_chunk_match_via_tail(self):
        self.w._scan_output_alerts("...Traceback (most re")
        self.w._scan_output_alerts("cent call last):\n  File x")
        self.app.processEvents()
        self.assertEqual(len(self.hits), 1)

    def test_mute_window_dedups_and_key_unmutes(self):
        self.w._scan_output_alerts("FAILED a\n")
        self.w._scan_output_alerts("FAILED b\n")  # 静默期内不重复提醒
        self.app.processEvents()
        self.assertEqual(len(self.hits), 1)
        self.w._alert_muted_until = 0.0  # 等价于用户按键解除
        self.w._scan_output_alerts("FAILED c\n")
        self.app.processEvents()
        self.assertEqual(len(self.hits), 2)

    def test_alt_screen_not_scanned(self):
        self.w.stream.feed("\x1b[?1049h")
        self.w._scan_output_alerts("FAILED in tui\n")
        self.app.processEvents()
        self.assertEqual(self.hits, [])
        self.w.stream.feed("\x1b[?1049l")

    def test_screen_changes_follow_output_order(self):
        for mode in (b'47', b'1047', b'1049', b'25;1049'):
            enter = b'\x1b[?' + mode + b'h'
            leave = b'\x1b[?' + mode + b'l'
            data = enter + b'FAILED preview' + leave
            for cut in range(len(data) + 1):
                with self.subTest(mode=mode, cut=cut):
                    self.w._on_output(data[:cut])
                    self.w._on_output(data[cut:])
                    self.assertFalse(self.w.screen._in_alt_screen)
                    self.assertEqual(self.hits, [])
                    self.assertEqual(self.w._alert_muted_until, 0)

    def test_main_screen_failure_after_tui_is_not_muted(self):
        self.w._on_output(b'\x1b[?1049hFAILED preview')
        self.assertEqual(self.hits, [])
        self.w._on_output(b'\x1b[?1049lFAILED build\r\n')
        self.assertEqual(self.hits, [r'\bFAILED\b'])

    def test_no_join_across_screens_or_processes(self):
        self.w._on_output(b'FAIL\x1b[?1049hpreview\x1b[?1049lED\r\nFAIL')
        self.w._reset_process_screen()
        self.w._on_output(b'ED\r\n')
        self.assertEqual(self.hits, [])
        self.w._on_output(b'FAILED test\r\n\x1b[?1049h')
        self.assertEqual(len(self.hits), 1)
        self.w._reset_process_screen()
        self.w._on_output(b'FAILED another test\r\n')
        self.assertEqual(len(self.hits), 2)

    def test_disabled_via_output_path(self):
        TerminalWidget.set_output_alert_rules(DEFAULTS, False)
        # 走真实输出路径：开关关闭时不扫描
        self.w._on_output(b"FAILED x\n")
        self.app.processEvents()
        self.assertEqual(self.hits, [])

    def test_output_path_end_to_end(self):
        # 真实 _on_output 路径（含解码/过滤）也能命中
        self.w._on_output(b"\x1b[31mTraceback (most recent call last)\x1b[0m\r\n")
        self.app.processEvents()
        self.assertEqual(len(self.hits), 1)

    def test_cursor_edits_do_not_join_unrelated_text(self):
        for control in (b'\r', b'\b', b'\x1b[2J', b'\x1b[2K', b'\x1b[5;2H',
                        b'\x1b[A', b'\x1b[10G', b'\x1bD'):
            with self.subTest(control=control):
                for byte in b'FAIL' + control + b'ED\r\n':
                    self.w._on_output(bytes([byte]))
                self.assertEqual(self.hits, [])

    def test_tail_truncation_does_not_create_a_word_or_line_start(self):
        TerminalWidget.set_output_alert_rules([r'\bFAILED\b', '^fatal:'], True)
        for word in (b'FAILED', b'fatal:'):
            self.w._on_output(b'X' + word.ljust(256))
            self.w._on_output(b'\r\n')
            self.assertEqual(self.hits, [])
        self.w._on_output(b'x' * 400 + b' FAIL')
        self.w._on_output(b'ED build\r\n')
        self.assertEqual(self.hits, [r'\bFAILED\b'])

    def test_line_start_after_previous_output(self):
        TerminalWidget.set_output_alert_rules(['^fatal:'], True)
        self.w._on_output(b'info\r\n\x1b[31mfa')
        self.w._on_output(b'tal: missing item\x1b[0m\r\n')
        self.assertEqual(self.hits, ['^fatal:'])

    def test_rule_changes_discard_old_text_and_mute(self):
        self.w._on_output(b'FAIL')
        TerminalWidget.set_output_alert_rules(DEFAULTS, False)
        self.w._on_output(b' other output ')
        TerminalWidget.set_output_alert_rules(DEFAULTS, True)
        self.w._on_output(b'ED\r\n')
        self.assertEqual(self.hits, [])
        self.w._on_output(b'FAILED build\r\n')
        TerminalWidget.set_output_alert_rules(['warning'], True)
        self.w._on_output(b'warning\r\n')
        self.assertEqual(self.hits, [r'\bFAILED\b', 'warning'])

    def test_same_rules_keep_inflight_match_and_mute(self):
        self.w._on_output(b'FAIL')
        TerminalWidget.set_output_alert_rules(DEFAULTS, True)
        self.w._on_output(b'ED\r\n')
        TerminalWidget.set_output_alert_rules(DEFAULTS, True)
        self.w._on_output(b'FAILED again\r\n')
        self.assertEqual(self.hits, [r'\bFAILED\b'])

    def test_packet_end_is_not_a_word_boundary(self):
        from PyQt6.QtTest import QTest
        data = b'FAILED\x1b[0m_COUNT=0\r\n'
        for cut in range(len(data) + 1):
            self.w._on_output(data[:cut])
            self.app.processEvents()
            self.w._on_output(data[cut:])
        QTest.qWait(160)
        self.assertEqual(self.hits, [])
        self.w._on_output(b'FAILED')
        QTest.qWait(160)
        self.assertEqual(self.hits, [r'\bFAILED\b'])

    def test_pending_word_finalized_on_screen_change_or_exit(self):
        self.w._on_output(b'FAILED')
        self.w._on_output(b'\x1b[?1049h')
        self.assertEqual(len(self.hits), 1)
        self.w._reset_process_screen()
        self.w._on_output(b'FAILED')
        self.w._on_process_finished(1)
        self.assertEqual(len(self.hits), 2)

    def test_pending_word_does_not_cross_reset_or_disable(self):
        from PyQt6.QtTest import QTest
        self.w._on_output(b'FAILED')
        self.w._reset_process_screen()
        self.w._on_output(b'FAILED')
        TerminalWidget.set_output_alert_rules(DEFAULTS, False)
        QTest.qWait(160)
        self.assertEqual(self.hits, [])

    def test_console_resize_repaint_does_not_repeat_restored_errors(self):
        self.w.stream.feed('ok\r\nFAILED archived\r\n')
        repaint = b'\x1b[?25l\x1b[8;24;80t\x1b[Hok\x1b[K\r\nFAILED archived\x1b[K\r\n\x1b[?25h'
        for byte in repaint:
            self.w._on_output(bytes([byte]))
        self.assertEqual(self.hits, [])
        self.w._on_output(repaint + b'FAILED new\r\n')
        self.assertEqual(self.hits, [r'\bFAILED\b'])

    def test_console_new_error_in_resize_frame_is_not_suppressed(self):
        self.w.stream.feed('ok\r\nFAILED archived\r\n')
        self.w._on_output(b'\x1b[?25l\x1b[8;24;80t\x1b[Hok\x1b[K\r\nFAILED archived\x1b[K\r\n'
                          b'FAILED new\x1b[K\r\n\x1b[?25h')
        self.assertEqual(self.hits, [r'\bFAILED\b'])

    def test_console_return_repaints_archived_error_and_new_output(self):
        self.w.stream.feed('ok\r\nFAILED archived\r\n')
        self.w._on_output(b'\x1b[?25l\x1b[?1049h\x1b[HFAILED preview\x1b[?25h')
        frame = b'\x1b[?25l\x1b[?1049l\x1b[HFAILED archived\x1b[K\r\nFAILED_COUNT=0\x1b[K\r\x1b[?25h'
        for byte in frame:
            self.w._on_output(bytes([byte]))
        self.assertEqual(self.hits, [])
        self.w._on_output(b'FAILED archived\r\n')
        self.assertEqual(self.hits, [r'\bFAILED\b'])

    def test_invalid_pattern_skipped(self):
        TerminalWidget.set_output_alert_rules(['[bad', r'\bGOOD\b'], True)
        self.assertEqual([p for p, _ in TerminalWidget._ALERT_COMPILED],
                         [r'\bGOOD\b'])


if __name__ == '__main__':
    unittest.main()
