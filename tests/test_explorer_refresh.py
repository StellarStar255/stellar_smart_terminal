"""Explorer 刷新回归测试：强制全量重扫必须能看到"watcher 漏掉"的变更。

背景：QFileSystemModel 对抓取过的目录节点做永久缓存，旧实现的
setRootPath("")/setRootPath(current) 技巧只会重新枚举根目录本身，已展开
子目录里丢失的变更永远补不回来。真实触发场景是 FSEvents 丢事件 / 网络卷
上远端写入无本地事件——测试里用 DontWatchForChanges 关闭监听来等价模拟
（monkeypatch 模型类，保证 refresh() 重建出来的新模型同样没有 watcher，
这样"新文件出现"只能归因于强制重扫本身）。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_explorer_refresh.py -v
"""
import os
import sys
import tempfile
import shutil
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtWidgets import QApplication, QLineEdit, QAbstractItemView
from PyQt6.QtCore import QEvent, QEventLoop, QItemSelectionModel, QPoint, Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtGui import QFileSystemModel

import explorer_widget
from explorer_widget import ExplorerPanel, FilteredFileSystemModel


class _UnwatchedModel(FilteredFileSystemModel):
    """关闭文件系统监听的模型：模拟 watcher 丢事件/失效的环境。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setOption(QFileSystemModel.Option.DontWatchForChanges, True)


class ExplorerRefreshTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        # realpath：Windows 上 TEMP 是 8.3 短路径（RUNNER~1），Qt 返回的是
        # 长路径，先解析成长路径才能与 Qt 侧的路径对得上
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='explorer_refresh_'))
        self.sub = os.path.join(self.tmp, 'subdir')
        os.makedirs(self.sub)
        open(os.path.join(self.tmp, 'root_a.txt'), 'w').close()
        open(os.path.join(self.sub, 'sub_a.txt'), 'w').close()

        # 让面板初始模型与 refresh() 重建的模型都不带 watcher
        self._orig_model_cls = explorer_widget.FilteredFileSystemModel
        explorer_widget.FilteredFileSystemModel = _UnwatchedModel

        # patch 之后构造，_setup_ui 与 refresh() 用的都是 _UnwatchedModel
        self.panel = ExplorerPanel()
        self.assertIsInstance(self.panel.model, _UnwatchedModel)
        self.panel.set_root_path(self.tmp)
        self._wait_loaded(self.panel.model, self.tmp)

    def tearDown(self):
        explorer_widget.FilteredFileSystemModel = self._orig_model_cls
        self.panel.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tick(self, ms=3000):
        """跑一轮安全网：指纹现在在工作线程算，等它经信号回到 GUI 线程。"""
        import time
        self.panel._auto_refresh_tick()
        deadline = time.monotonic() + ms / 1000
        while self.panel._fingerprint_inflight and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()

    def _wait_loaded(self, model, path, ms=3000):
        """等待模型异步装载 path 的目录内容。"""
        loaded = []
        model.directoryLoaded.connect(loaded.append)
        if model.canFetchMore(model.index(path)):
            model.fetchMore(model.index(path))
        loop = QEventLoop()

        def check(p):
            if p == path:
                loop.quit()

        model.directoryLoaded.connect(check)
        QTimer.singleShot(ms, loop.quit)
        # 可能在 connect 前就已装载完：rowCount > 0 则直接返回
        if model.rowCount(model.index(path)) > 0:
            return
        loop.exec()

    def _expand_sub(self):
        proxy = self.panel._proxy
        idx = proxy.mapFromSource(self.panel.model.index(self.sub))
        self.assertTrue(idx.isValid())
        self.panel.tree_view.expand(idx)
        self._wait_loaded(self.panel.model, self.sub)

    @staticmethod
    def _norm(p):
        """归一化路径再比较：Qt 的 filePath() 用正斜杠，os 路径在 Windows
        上是反斜杠，直接字符串比对在 Windows CI 会失败。"""
        return os.path.normcase(os.path.normpath(p))

    def _fingerprint_keys(self):
        return {self._norm(p) for p in self.panel._auto_refresh_fingerprints}

    def _visible_names(self, dir_path):
        proxy = self.panel._proxy
        parent = proxy.mapFromSource(self.panel.model.index(dir_path))
        return sorted(
            proxy.fileName(proxy.index(r, 0, parent))
            for r in range(proxy.rowCount(parent))
        )

    def test_refresh_rescans_expanded_subdir(self):
        """watcher 失效时，↻ 刷新必须能看到已展开子目录里的新文件（旧实现败）。"""
        self._expand_sub()
        self.assertEqual(self._visible_names(self.sub), ['sub_a.txt'])

        open(os.path.join(self.sub, 'sub_b_new.txt'), 'w').close()
        open(os.path.join(self.tmp, 'root_b_new.txt'), 'w').close()

        self.panel.refresh()
        self._wait_loaded(self.panel.model, self.tmp)
        self._wait_loaded(self.panel.model, self.sub)
        self.app.processEvents()

        self.assertIn('root_b_new.txt', self._visible_names(self.tmp))
        self.assertIn('sub_b_new.txt', self._visible_names(self.sub))

    def test_refresh_preserves_expansion(self):
        """refresh() 重建模型后，之前展开的子目录仍处于展开状态。"""
        self._expand_sub()
        self.panel.refresh()
        self._wait_loaded(self.panel.model, self.tmp)
        self.app.processEvents()
        proxy = self.panel._proxy
        idx = proxy.mapFromSource(self.panel.model.index(self.sub))
        self.assertTrue(idx.isValid())
        self.assertTrue(self.panel.tree_view.isExpanded(idx))

    def test_refresh_preserves_multiselection_across_folders(self):
        self._expand_sub()
        tree = self.panel.tree_view
        proxy = self.panel._proxy
        flags = QItemSelectionModel.SelectionFlag
        paths = [os.path.join(self.tmp, 'root_a.txt'), os.path.join(self.sub, 'sub_a.txt')]
        for path in paths:
            idx = proxy.mapFromSource(self.panel.model.index(path))
            tree.selectionModel().select(idx, flags.Select | flags.Rows)
        tree.selectionModel().setCurrentIndex(idx, flags.NoUpdate)
        self.panel.refresh()
        QTest.qWait(100)
        self.assertEqual({self._norm(proxy.filePath(i)) for i in tree.selectionModel().selectedRows()},
                         {self._norm(path) for path in paths})
        self.assertEqual(self._norm(proxy.filePath(tree.currentIndex())), self._norm(paths[-1]))

    def test_refresh_does_not_override_next_selection(self):
        tree = self.panel.tree_view
        proxy = self.panel._proxy
        tree.setCurrentIndex(proxy.mapFromSource(self.panel.model.index(self.sub)))
        self.panel.refresh()
        new_path = os.path.join(self.tmp, 'root_a.txt')
        tree.setCurrentIndex(proxy.mapFromSource(self.panel.model.index(new_path)))
        QTest.qWait(100)
        self.assertEqual(self._norm(proxy.filePath(tree.currentIndex())), self._norm(new_path))

    def test_refresh_during_rename_waits_for_commit_or_cancel(self):
        self.panel.show()
        tree = self.panel.tree_view
        path = os.path.join(self.tmp, 'root_a.txt')
        for key in (Qt.Key.Key_Escape, Qt.Key.Key_Return):
            old_model = self.panel.model
            self.panel._rename_item(path)
            self.app.processEvents()
            editor = tree.findChild(QLineEdit)
            editor.setText('renamed.txt')
            self._tick()
            new_file = os.path.join(self.tmp, f'added-{key.value}.txt')
            open(new_file, 'w').close()
            self._tick()
            self.panel.refresh()
            self.assertIs(self.panel.model, old_model)
            self.assertEqual(editor.text(), 'renamed.txt')
            QTest.keyClick(editor, key)
            # The renamed entry can appear before the directory scan completes.
            for _ in range(300):
                QTest.qWait(10)
                if self.panel.model is not old_model and os.path.basename(new_file) in self._visible_names(self.tmp):
                    break
            self.assertIsNot(self.panel.model, old_model)
            self.assertEqual(os.path.isfile(path), key == Qt.Key.Key_Escape)
            self.assertIn(os.path.basename(new_file), self._visible_names(self.tmp))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, 'renamed.txt')))

    def test_refresh_keeps_scrolled_file_at_top(self):
        from pathlib import Path
        root = Path(self.tmp) / 'catalog'
        root.mkdir()
        for i in range(160):
            (root / f'entry-{i:03}.txt').touch()
        self.panel.resize(320, 300)
        self.panel.show()
        self.panel.set_root_path(str(root))
        self._wait_loaded(self.panel.model, str(root))
        tree = self.panel.tree_view
        target = str(root / 'entry-100.txt')
        tree.scrollTo(self.panel._proxy.mapFromSource(self.panel.model.index(target)),
                      QAbstractItemView.ScrollHint.PositionAtTop)
        top = QPoint(32, 0)
        self.assertEqual(self._norm(self.panel._proxy.filePath(tree.indexAt(top))), self._norm(target))
        (root / '000-new.txt').touch()
        self.panel.refresh()
        # The directory worker and the queued scroll restoration complete
        # separately. Check the final sorted tree, never an intermediate row.
        for _ in range(300):
            QTest.qWait(10)
            if self.panel._refresh_scroll is None and tree.model().rowCount(tree.rootIndex()) == 161:
                break
        self.assertIsNone(self.panel._refresh_scroll)
        self.assertEqual(tree.model().rowCount(tree.rootIndex()), 161)
        self.assertEqual(self._norm(self.panel._proxy.filePath(tree.indexAt(top))), self._norm(target))

        # Changing the root during asynchronous loading takes priority.
        self.panel.refresh()
        self.panel.set_root_path(self.sub)
        self._wait_loaded(self.panel.model, self.sub)
        self.app.processEvents()
        self.assertEqual(self.panel._proxy.fileName(tree.indexAt(top)), 'sub_a.txt')

    def test_rename_key_ignores_multiple_rows_with_the_same_row_number(self):
        self.panel.show()
        self._expand_sub()
        tree = self.panel.tree_view
        proxy = self.panel._proxy
        first = proxy.mapFromSource(self.panel.model.index(self.sub))
        second = proxy.mapFromSource(self.panel.model.index(os.path.join(self.sub, 'sub_a.txt')))
        self.assertEqual(first.row(), second.row())
        tree.setCurrentIndex(first)
        flags = QItemSelectionModel.SelectionFlag
        tree.selectionModel().select(second, flags.Rows | flags.Select)
        for key in (Qt.Key.Key_Return, Qt.Key.Key_F2):
            QTest.keyClick(tree, key)
            QTest.qWait(30)
            self.assertNotEqual(tree.state(), QAbstractItemView.State.EditingState)
            self.assertEqual(len(tree.selectionModel().selectedRows()), 2)

    def test_auto_refresh_detects_subdir_change(self):
        """自动刷新兜底：已展开子目录里的变化也要能触发刷新。"""
        self._expand_sub()
        self.panel.show()  # tick 里有 isVisible() 守卫
        self.app.processEvents()

        self._tick()  # 第一轮：建基线，不刷新
        self.assertIn(self._norm(self.sub), self._fingerprint_keys())

        open(os.path.join(self.sub, 'sub_c_new.txt'), 'w').close()
        self._tick()  # 第二轮：发现子目录变化 → refresh
        self._wait_loaded(self.panel.model, self.sub)
        self.app.processEvents()
        self.assertIn('sub_c_new.txt', self._visible_names(self.sub))

    def test_auto_refresh_empty_dir_baseline(self):
        """空目录的基线不能被当成"未初始化"：从空到非空的变化必须触发刷新。"""
        empty_root = os.path.join(self.tmp, 'empty_root')
        os.makedirs(empty_root)
        self.panel.set_root_path(empty_root)
        self._wait_loaded(self.panel.model, empty_root)
        self.panel.show()
        self.app.processEvents()

        self._tick()  # 建基线（空集合也是合法基线）
        self.assertIn(self._norm(empty_root), self._fingerprint_keys())

        open(os.path.join(empty_root, 'first.txt'), 'w').close()
        self._tick()  # 旧实现在这里把变化吞成"建基线"
        self._wait_loaded(self.panel.model, empty_root)
        self.app.processEvents()
        self.assertIn('first.txt', self._visible_names(empty_root))


if __name__ == '__main__':
    unittest.main()
