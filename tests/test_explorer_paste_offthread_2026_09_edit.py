# -*- coding: utf-8 -*-
"""explorer 粘贴 / 拖放前的目录大小统计与覆盖 rmtree 不能在 GUI 线程跑。

审查发现：_handle_drop_copy / _clipboard_paste_into 把复制本身交给了工作
线程，但复制前的 local_entry_size（os.walk 最多 5 万条目）和"覆盖"时的
shutil.rmtree(dst) 仍在 GUI 线程同步执行——大目录期间窗口整个冻住。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_explorer_paste_offthread_2026_09_edit.py -v
"""
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402
from message_box import MessageBox as QMessageBox

import explorer_clipboard  # noqa: E402
import explorer_common  # noqa: E402
import explorer_widget  # noqa: E402
from explorer_widget import ExplorerPanel  # noqa: E402


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='explorer_paste_'))
        self.panel = ExplorerPanel()
        self.panel.set_root_path(self.tmp)
        self.app.processEvents()
        self.src = os.path.join(self.tmp, 'srcdir')
        os.makedirs(self.src)
        with open(os.path.join(self.src, 'f.txt'), 'w') as f:
            f.write('data')
        self.target = os.path.join(self.tmp, 'target')
        os.makedirs(self.target)
        self.gui_ident = threading.get_ident()

    def tearDown(self):
        explorer_clipboard.clear()
        self.panel.deleteLater()
        for _ in range(3):
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _spy(self, module, name):
        """记录 module.name 每次被调用时所在线程，返回 (patcher, 记录列表)。"""
        seen = []
        orig = getattr(module, name)

        def wrapper(*a, **k):
            seen.append(threading.get_ident())
            return orig(*a, **k)
        return mock.patch.object(module, name, side_effect=wrapper), seen

    def _assert_off_gui(self, seen, what):
        self.assertTrue(seen, f"{what} 没有被调用")
        self.assertNotIn(self.gui_ident, seen, f"{what} 在 GUI 线程里跑了")


class TestDropCopy(_Base):
    def test_size_scan_off_gui_thread(self):
        patcher, seen = self._spy(explorer_widget, 'local_entry_size')
        with patcher:
            self.panel._handle_drop_copy([self.src], self.target)
        self._assert_off_gui(seen, 'local_entry_size')
        self.assertTrue(os.path.isfile(os.path.join(self.target, 'srcdir', 'f.txt')))

    def _make_existing_dst(self):
        dst = os.path.join(self.target, 'srcdir')
        os.makedirs(dst)
        with open(os.path.join(dst, 'old.txt'), 'w') as f:
            f.write('old')
        return dst

    def test_overwrite_rmtree_off_gui_thread(self):
        """拖放冲突走和粘贴同一个四选一框（保留二者 / 跳过 / 覆盖 / 取消）。"""
        dst = self._make_existing_dst()
        patcher, seen = self._spy(shutil, 'rmtree')
        with patcher, mock.patch.object(
                explorer_common, 'resolve_paste_conflict',
                return_value=('overwrite', False)) as ask, \
                mock.patch.object(QMessageBox, 'question') as legacy:
            self.panel._handle_drop_copy([self.src], self.target)
        self.assertFalse(legacy.called, "拖放不该再走老的 是/否 覆盖提问")
        self.assertEqual(ask.call_args.args[1:], ('srcdir', None))
        self._assert_off_gui(seen, 'shutil.rmtree')
        self.assertFalse(os.path.exists(os.path.join(dst, 'old.txt')))
        self.assertTrue(os.path.isfile(os.path.join(dst, 'f.txt')))

    def test_drop_skip_leaves_target_untouched(self):
        dst = self._make_existing_dst()
        with mock.patch.object(explorer_common, 'resolve_paste_conflict',
                               return_value=('skip', False)), \
                mock.patch.object(QMessageBox, 'question',
                                  return_value=QMessageBox.StandardButton.No), \
                mock.patch.object(QMessageBox, 'warning') as warn:
            self.panel._handle_drop_copy([self.src], self.target)
        self.assertFalse(warn.called)
        self.assertTrue(os.path.exists(os.path.join(dst, 'old.txt')))
        self.assertFalse(os.path.exists(os.path.join(dst, 'f.txt')))
        self.assertFalse(os.path.exists(os.path.join(self.target, 'srcdir (1)')))

    def test_drop_keep_both_copies_with_suffix(self):
        dst = self._make_existing_dst()
        with mock.patch.object(explorer_common, 'resolve_paste_conflict',
                               return_value=('keep', False)), \
                mock.patch.object(QMessageBox, 'question',
                                  return_value=QMessageBox.StandardButton.No):
            self.panel._handle_drop_copy([self.src], self.target)
        self.assertTrue(os.path.exists(os.path.join(dst, 'old.txt')), "原目标不能动")
        self.assertTrue(os.path.isfile(os.path.join(self.target, 'srcdir (1)', 'f.txt')),
                        "保留二者 → 加 (1) 尾缀另存")

    def test_drop_cancel_stops_remaining_items(self):
        """取消：中止剩余条目（后面没冲突的也不再复制）。"""
        self._make_existing_dst()
        other = os.path.join(self.tmp, 'other.txt')
        with open(other, 'w') as f:
            f.write('x')
        with mock.patch.object(explorer_common, 'resolve_paste_conflict',
                               return_value=None), \
                mock.patch.object(QMessageBox, 'question',
                                  return_value=QMessageBox.StandardButton.No):
            self.panel._handle_drop_copy([self.src, other], self.target)
        self.assertFalse(os.path.exists(os.path.join(self.target, 'other.txt')))

    def test_drop_sticky_decision_asks_once(self):
        """勾了「对剩余冲突应用相同操作」：第二个冲突不再弹框。"""
        self._make_existing_dst()
        src2 = os.path.join(self.tmp, 'srcdir2')
        os.makedirs(src2)
        with open(os.path.join(src2, 'g.txt'), 'w') as f:
            f.write('g')
        os.makedirs(os.path.join(self.target, 'srcdir2'))
        calls = []

        def _ask(parent, name, sticky):
            calls.append((name, sticky))
            return ('skip', True)
        with mock.patch.object(explorer_common, 'resolve_paste_conflict',
                               side_effect=_ask), \
                mock.patch.object(QMessageBox, 'question',
                                  return_value=QMessageBox.StandardButton.No):
            self.panel._handle_drop_copy([self.src, src2], self.target)
        self.assertEqual(calls, [('srcdir', None), ('srcdir2', 'skip')])
        self.assertFalse(os.path.exists(os.path.join(self.target, 'srcdir2', 'g.txt')))


class TestClipboardPaste(_Base):
    def test_remote_keep_both_picks_name_after_download(self):
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        from types import SimpleNamespace
        from ssh_session import RemoteEntry

        folder = Path(self.target)
        entry = RemoteEntry("map.txt", "/map.txt", False)
        (folder / entry.name).write_bytes(b"original")

        def download(remote, local):
            (folder / "map (1).txt").write_bytes(b"concurrent")
            Path(local).write_bytes(b"incoming")

        with ThreadPoolExecutor(max_workers=1) as worker:
            session = SimpleNamespace(is_connected=lambda: True, stat=lambda path: entry,
                                      submit=worker.submit, download=download)
            explorer_clipboard.set_items([("remote", "test", entry.path, session)])
            with mock.patch.object(self.panel, "_resolve_paste_conflict", return_value=("keep", False)), \
                    mock.patch.object(QMessageBox, "warning") as warning:
                self.panel._clipboard_paste_into(self.target)
            warning.assert_not_called()
        self.assertEqual((folder / entry.name).read_bytes(), b"original")
        self.assertEqual((folder / "map (1).txt").read_bytes(), b"concurrent")
        self.assertEqual((folder / "map (2).txt").read_bytes(), b"incoming")

    def test_size_scan_off_gui_thread(self):
        explorer_clipboard.set_items([("local", self.src)])
        patcher, seen = self._spy(explorer_widget, 'local_entry_size')
        with patcher:
            self.panel._clipboard_paste_into(self.target)
        self._assert_off_gui(seen, 'local_entry_size')
        self.assertTrue(os.path.isfile(os.path.join(self.target, 'srcdir', 'f.txt')))

    def test_overwrite_rmtree_off_gui_thread(self):
        dst = os.path.join(self.target, 'srcdir')
        os.makedirs(dst)
        with open(os.path.join(dst, 'old.txt'), 'w') as f:
            f.write('old')
        explorer_clipboard.set_items([("local", self.src)])
        patcher, seen = self._spy(shutil, 'rmtree')
        with patcher, mock.patch.object(
                explorer_common, 'resolve_paste_conflict',
                return_value=('overwrite', False)):
            self.panel._clipboard_paste_into(self.target)
        self._assert_off_gui(seen, 'shutil.rmtree')
        self.assertFalse(os.path.exists(os.path.join(dst, 'old.txt')))
        self.assertTrue(os.path.isfile(os.path.join(dst, 'f.txt')))

    def test_skip_conflict_leaves_target_untouched(self):
        """冲突框选「跳过」：目标原样保留、不复制、不报错。"""
        dst = os.path.join(self.target, 'srcdir')
        os.makedirs(dst)
        with open(os.path.join(dst, 'old.txt'), 'w') as f:
            f.write('old')
        explorer_clipboard.set_items([("local", self.src)])
        with mock.patch.object(explorer_common, 'resolve_paste_conflict',
                               return_value=('skip', False)), \
                mock.patch.object(QMessageBox, 'warning') as warn:
            self.panel._clipboard_paste_into(self.target)
        self.assertFalse(warn.called, "跳过不该报错")
        self.assertTrue(os.path.exists(os.path.join(dst, 'old.txt')), "跳过不该动目标")
        self.assertFalse(os.path.exists(os.path.join(dst, 'f.txt')), "跳过不该复制")
        self.assertFalse(os.path.exists(os.path.join(self.target, 'srcdir (1)')),
                         "跳过不该加尾缀另存")

    def test_overwrite_failure_is_reported_not_copied(self):
        """覆盖前的 rmtree 失败：条目记为失败，不会再往已存在的目标上复制。"""
        dst = os.path.join(self.target, 'srcdir')
        os.makedirs(dst)
        explorer_clipboard.set_items([("local", self.src)])
        with mock.patch.object(shutil, 'rmtree', side_effect=OSError('busy')), \
                mock.patch.object(explorer_common, 'resolve_paste_conflict',
                                  return_value=('overwrite', False)), \
                mock.patch.object(QMessageBox, 'warning') as warn:
            self.panel._clipboard_paste_into(self.target)
        self.assertTrue(warn.called, "覆盖失败没有报错")
        self.assertFalse(os.path.exists(os.path.join(dst, 'f.txt')))


if __name__ == '__main__':
    unittest.main()
