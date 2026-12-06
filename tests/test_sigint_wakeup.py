# -*- coding: utf-8 -*-
"""Ctrl+C 两步退出：不再靠 120ms 常驻定时器轮询唤醒解释器。

审查发现：install_sigint_handler 用一个 120ms 的常驻 QTimer 让 Python 信号
处理器有机会执行，空闲时也每秒 8 次唤醒。修复：signal.set_wakeup_fd 挂到
socketpair 上，QSocketNotifier 收到字节才处理；"4 秒内再按一次"用单发定时器。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_sigint_wakeup.py -v
"""
import os
import json
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication
import pytest


@pytest.mark.skipif(sys.platform == 'win32', reason='os.kill(SIGINT) semantics differ on Windows')
def test_two_interrupts_preserve_workspace_across_relaunch(tmp_path):
    cfg = tmp_path / '.smart_terminal_config.json'
    entries = []
    for name, color in [('atlas', '#bb5522'), ('brook', '#338866'), ('cove', '#4455aa')]:
        directory = tmp_path / name
        directory.mkdir()
        entries.append(dict(window_id=name, cwd=str(directory), color=color))
    order = ['cove', 'atlas', 'brook']
    cfg.write_text(json.dumps({'workspace_snapshot': {'ts': 0, 'windows': entries},
                               'navigator_manual_order': order, 'navigator_sort_mode': 'manual',
                               'navigator_dock_mode': 'embed', 'navigator_folded': True,
                               'onboarding_shown': True}))

    def window_values(snapshot):
        return [(w['window_id'], w['cwd'], w['color']) for w in snapshot['windows']]

    # Sample live windows before sending real SIGINTs through the normal entry point.
    driver = """
import json, os, signal
import app
from PyQt6.QtCore import QTimer
from unittest.mock import patch

class ObservedApplication(app.SmartTerminalApplication):
    def exec(self):
        def interrupt():
            windows = app.MainWindow._collect_windows_snapshot()
            print('WINDOWS ' + json.dumps({'windows': windows}), flush=True)
            by_id = {id(w): w for w in self.topLevelWidgets() if isinstance(w, app.MainWindow)}
            nav = next(iter(by_id.values())).nav_panel
            nav._force_refresh()
            nav.window_menu_button.click()
            ids = [by_id[a.data()]._workspace_id for a in nav._folded_menu.actions() if a.data()]
            print('MENU ' + json.dumps(ids), flush=True)
            for window in by_id.values():
                if window._workspace_id == 'cove':
                    window._set_window_color('#aa5588')
            os.kill(os.getpid(), signal.SIGINT)
            QTimer.singleShot(150, lambda: os.kill(os.getpid(), signal.SIGINT))
        QTimer.singleShot(int(os.environ['TEST_INTERRUPT_DELAY']), interrupt)
        return super().exec()

app.SmartTerminalApplication = ObservedApplication
with patch.object(app, '_ensure_linux_desktop_file'):
    app.main()
"""
    expected = window_values({'windows': entries})
    # Quit once during the short gap before secondary windows are restored, too.
    for delay in (800, 0, 800):
        result = subprocess.run([sys.executable, '-c', driver], cwd=Path(__file__).resolve().parents[1],
                                env={**os.environ, 'STELLAR_DATA_DIR': str(tmp_path),
                                     'TEST_INTERRUPT_DELAY': str(delay)},
                                capture_output=True, text=True, timeout=20, check=True)
        live = next(line.removeprefix('WINDOWS ') for line in result.stdout.splitlines()
                    if line.startswith('WINDOWS '))
        assert window_values(json.loads(live)) == (expected if delay else expected[:1])
        menu = next(line.removeprefix('MENU ') for line in result.stdout.splitlines()
                    if line.startswith('MENU '))
        assert json.loads(menu) == (order if delay else ['atlas'])
        assert 'Press Ctrl+C again' in result.stderr
        # A change just before exit must reach disk, even before the next autosave.
        expected[-1] = ('cove', str(tmp_path / 'cove'), '#aa5588')
        saved = json.loads(cfg.read_text())
        assert window_values(saved['workspace_snapshot']) == expected
        assert saved['navigator_manual_order'] == order


@unittest.skipIf(sys.platform == 'win32', 'os.kill(SIGINT) semantics differ on Windows')
class TestSigintWakeup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._old_handler = signal.getsignal(signal.SIGINT)
        self._old_wakeup = signal.set_wakeup_fd(-1)
        signal.set_wakeup_fd(self._old_wakeup)

    def tearDown(self):
        # 拆掉本次安装的通知器/套接字，恢复 pytest 自己的处理器
        cleanup = getattr(self.app, '_sigint_cleanup', None)
        if cleanup is not None:
            cleanup()
        signal.set_wakeup_fd(self._old_wakeup)
        signal.signal(signal.SIGINT, self._old_handler)

    def _pump(self, seconds, until=lambda: False):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not until():
            self.app.processEvents()
            time.sleep(0.005)

    def test_ctrl_c_is_handled_without_polling_timer(self):
        import app as app_mod
        notes = []
        app_mod.install_sigint_handler(self.app, notify=notes.append)

        timer = getattr(self.app, '_sigint_timer', None)
        self.assertTrue(timer is None or not timer.isActive(),
                        "仍在用常驻定时器轮询信号")

        state = self.app._sigint_state
        self.assertFalse(state['armed'])
        os.kill(os.getpid(), signal.SIGINT)
        self._pump(1.0, until=lambda: state['armed'])
        self.assertTrue(state['armed'], "SIGINT 没有经 wakeup fd 唤醒事件循环")
        self.assertTrue(notes and 'Ctrl+C' in notes[-1], "第一次 Ctrl+C 应打印提示")

    def test_disarm_after_window_uses_single_shot_timer(self):
        import app as app_mod
        app_mod.install_sigint_handler(self.app, notify=lambda _t: None,
                                       rearm_window=0.2)
        state = self.app._sigint_state
        os.kill(os.getpid(), signal.SIGINT)
        self._pump(1.0, until=lambda: state['armed'])
        self.assertTrue(state['armed'])
        self._pump(0.6, until=lambda: not state['armed'])
        self.assertFalse(state['armed'], "超过时间窗后应自动复位")


if __name__ == '__main__':
    unittest.main()
