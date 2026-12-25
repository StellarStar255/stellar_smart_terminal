# -*- coding: utf-8 -*-
"""GitPanel.shutdown() 等不到的后台线程不能随面板一起销毁。

全量测试偶发 "Fatal Python error: Aborted"，栈里是 fetch/status worker 仍在
subprocess.communicate() 里：shutdown() 先 cancel_running 再 wait(3s)、
terminate、wait(1s)，超时后就放弃；worker 的 parent 是面板，面板 deleteLater
时 Qt 连带析构一个仍在 running 的 QThread → abort 整个进程。

修复：shutdown() 结束时仍在跑的 worker 脱离父对象，由模块级集合持有到它
自己结束，绝不随面板销毁。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_git_panel_shutdown_orphan.py -v
"""
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QThread
from PyQt6.QtWidgets import QApplication


class _StubbornWorker(QThread):
    """terminate 对阻塞在 Python 里的线程无效，模拟卡在 communicate() 的 worker"""
    def __init__(self, parent, release: threading.Event):
        super().__init__(parent)
        self._release = release

    def run(self):
        self._release.wait(30)


class TestShutdownOrphansRunningWorkers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_panel_collected_immediately_after_worker_start(self):
        import gc
        import weakref
        from PyQt6.QtWidgets import QMainWindow
        import git_widget

        release = threading.Event()

        def launch():
            window = QMainWindow()
            window.cycle = window
            panel = git_widget.GitPanel(parent=window)
            window.setCentralWidget(panel)
            worker = _StubbornWorker(panel, release)
            panel._register_worker(worker)
            # Check before starting so a regression fails without aborting Qt.
            self.assertIsNone(worker.parent())
            worker.start()
            return weakref.ref(window), weakref.ref(worker)

        window_ref, worker_ref = launch()
        try:
            gc.collect()
            self.assertIsNone(window_ref())
            worker = worker_ref()
            self.assertIsNotNone(worker)
            self.assertTrue(worker.isRunning())
        finally:
            release.set()
            if worker_ref() is not None:
                self.assertTrue(worker_ref().wait(5000))
            self.app.processEvents()
        self.assertNotIn(worker, git_widget._LIVE_GIT_WORKERS)

    def test_parent_deletion_without_close_keeps_running_worker_alive(self):
        from PyQt6 import sip
        from PyQt6.QtCore import QEvent
        from PyQt6.QtWidgets import QWidget
        import git_widget

        parent = QWidget()
        panel = git_widget.GitPanel(parent=parent)
        release = threading.Event()
        worker = _StubbornWorker(panel, release)
        panel._register_worker(worker)
        worker.start()
        try:
            parent.deleteLater()
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.assertTrue(sip.isdeleted(panel))
            self.assertTrue(worker.isRunning())
            self.assertIsNone(worker.parent())
            self.assertIn(worker, git_widget._ORPHANED_WORKERS)
        finally:
            release.set()
            worker.wait(5000)
            self.app.processEvents()
        self.assertNotIn(worker, git_widget._ORPHANED_WORKERS)

    def test_cancel_running_shares_remaining_time_across_processes(self):
        from unittest.mock import Mock, patch
        from git_manager import GitManager

        manager = GitManager()
        processes = [Mock(), Mock()]
        manager._active_procs.update(processes)
        with (patch.object(manager, '_kill_proc') as terminate,
              patch('git_manager.time.monotonic', side_effect=[10, 10.25, 11.5])):
            manager.cancel_running(deadline=11)
        self.assertEqual(terminate.call_count, 2)
        waits = sorted(proc.wait.call_args.kwargs['timeout'] for proc in processes)
        self.assertEqual(waits, [0, .75])

    def test_one_shutdown_budget_for_all_repositories_and_workers(self):
        import time
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import git_widget
        from main_window_git import GitPanelMixin

        panels = [git_widget.GitPanel() for _ in range(2)]
        window = SimpleNamespace(_git_picker=Mock(), git_panel=panels[0],
                                 _pending_git_panels={'garden': panels[1]})
        release = threading.Event()
        workers = []
        try:
            for panel in panels:
                for _ in range(2):
                    worker = _StubbornWorker(panel, release)
                    panel._register_worker(worker)
                    workers.append(worker)
                    worker.start()
            with patch.object(git_widget.GitPanel, '_SHUTDOWN_WAIT_MS', 150):
                start = time.monotonic()
                GitPanelMixin._shutdown_git_panels(window)
                elapsed = time.monotonic() - start
            self.assertLess(elapsed, .45)
            self.assertFalse(window._pending_git_panels)
            self.assertTrue(set(workers) <= git_widget._ORPHANED_WORKERS)
        finally:
            release.set()
            for worker in workers:
                worker.wait(5000)
            self.app.processEvents()
            for panel in panels:
                panel.deleteLater()
        self.assertFalse(set(workers) & git_widget._ORPHANED_WORKERS)

    def test_running_worker_is_detached_from_panel(self):
        import git_widget
        panel = git_widget.GitPanel()
        release = threading.Event()
        try:
            panel._fetch_timer.stop()
            worker = _StubbornWorker(panel, release)
            panel._register_worker(worker)
            worker.start()
            self.assertTrue(worker.isRunning())

            # 把等待时间压短，别让测试真等 4 秒
            panel._SHUTDOWN_WAIT_MS = 50
            panel.shutdown()

            self.assertTrue(worker.isRunning(), "桩线程应仍在运行（terminate 对它无效）")
            self.assertIsNone(worker.parent(),
                              "仍在运行的 worker 必须脱离面板，否则面板析构时进程 abort")
            self.assertIn(worker, git_widget._ORPHANED_WORKERS)
        finally:
            release.set()
            worker.wait(5000)
            self.app.processEvents()
            panel.deleteLater()
            self.app.processEvents()
        self.assertNotIn(worker, git_widget._ORPHANED_WORKERS, "线程结束后应从孤儿集合移除")


if __name__ == '__main__':
    unittest.main()
