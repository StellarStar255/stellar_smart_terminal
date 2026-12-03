"""Explorer 双击目录必须能展开也能收起。

背景：QTreeView 自带 expandsOnDoubleClick，在发完 doubleClicked 信号后
还会再切换一次展开状态，与 _on_double_click 里的切换互相抵消。首次双击
时子项尚未装载、Qt 那次不生效所以能展开；之后每次双击都是「收起再展开」，
表现为文件夹弹开后再也合不上（Ubuntu 上用户实测）。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_explorer_dblclick_toggle.py -v
"""
import os
import shutil
import sys
import tempfile
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtCore import QEvent, Qt  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from explorer_widget import ExplorerPanel  # noqa: E402


class ExplorerDoubleClickToggleTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='explorer_dbl_'))
        self.sub = os.path.join(self.tmp, 'subdir')
        os.makedirs(self.sub)
        open(os.path.join(self.sub, 'child.txt'), 'w').close()
        self.panel = ExplorerPanel()
        self.panel.resize(400, 500)
        self.panel.show()
        self.panel.set_root_path(self.tmp)
        self._wait_loaded(self.tmp)

    def tearDown(self):
        self.panel.close()
        self.panel.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _wait_loaded(self, path, ms=3000):
        model = self.panel.model
        idx = model.index(path)
        if model.canFetchMore(idx):
            model.fetchMore(idx)
        for _ in range(ms // 10):
            if model.rowCount(model.index(path)) > 0:
                self.app.processEvents()
                return
            QTest.qWait(10)
        self.fail(f'Directory did not load: {path}')

    def _sub_index(self):
        idx = self.panel._proxy.mapFromSource(self.panel.model.index(self.sub))
        self.assertTrue(idx.isValid())
        return idx

    def _dblclick(self):
        """对 subdir 那一行发一次双击；索引每次重取（proxy 索引会失效）。"""
        tv = self.panel.tree_view
        idx = self._sub_index()
        tv.scrollTo(idx)
        QTest.mouseDClick(tv.viewport(), Qt.MouseButton.LeftButton,
                          pos=tv.visualRect(idx).center())
        self.app.processEvents()
        return tv.isExpanded(self._sub_index())

    @unittest.skipUnless(shutil.which('rg'), 'ripgrep not installed')
    def test_content_search_uses_same_wildcards_as_tree(self):
        from pathlib import Path
        root = Path(self.tmp)
        for name in ('apple.txt', '{apple,pear}.txt'):
            (root / name).write_text('orchard')
        hidden_dir = root / '{green,red}'
        hidden_dir.mkdir()
        (hidden_dir / 'notes.txt').write_text('orchard')
        panel = self.panel
        panel.set_project_filters(['{apple,pear}.txt', '{green,red}'])
        hits = []
        panel._search_result_signal.connect(lambda gen, rows, cut: hits.append(sorted(r[2] for r in rows)))
        panel._run_content_search_py(panel._search_gen, self.tmp, ['orchard'], True)
        self.assertTrue(panel._run_content_search_rg(panel._search_gen, self.tmp, ['orchard'], True, shutil.which('rg')))
        self.assertEqual(hits, [['apple.txt'], ['apple.txt']])

    def test_inline_rename_selects_entire_dotted_folder(self):
        from pathlib import Path
        from PyQt6.QtWidgets import QLineEdit
        root = Path(self.tmp) / 'library'
        target = root / 'samples.v2'
        target.mkdir(parents=True)
        self.panel.set_root_path(str(root))
        self._wait_loaded(str(root))
        tree = self.panel.tree_view
        index = self.panel._proxy.mapFromSource(self.panel.model.index(str(target)))
        tree.setCurrentIndex(index)
        tree.edit(index)
        self.app.processEvents()
        editor = tree.findChild(QLineEdit)
        self.assertEqual(editor.selectedText(), 'samples.v2')
        QTest.keyClick(editor, Qt.Key.Key_Escape)

    def test_inline_rename_selects_unicode_stem(self):
        from pathlib import Path
        from PyQt6.QtWidgets import QLineEdit
        root = Path(self.tmp) / 'catalog'
        root.mkdir()
        target = root / '🥝样本.txt'
        target.touch()
        self.panel.set_root_path(str(root))
        self._wait_loaded(str(root))
        self.panel._rename_item(str(target))
        QTest.qWait(20)
        editor = self.panel.tree_view.findChild(QLineEdit)
        self.assertEqual(editor.selectedText(), target.stem)
        QTest.keyClick(editor, Qt.Key.Key_Escape)

    def test_file_mouse_preview_pin_and_project_filters(self):
        from pathlib import Path
        from file_editor import FileEditorWidget
        from unittest.mock import patch

        pane = FileEditorWidget()
        self.addCleanup(pane.deleteLater)
        self.panel.file_edit_requested.connect(lambda path, line: pane.open_from_explorer(path))
        self.panel.file_preview_requested.connect(lambda path, line: pane.open_from_explorer(path, True))
        folder = Path(self.tmp) / 'catalog'
        folder.mkdir()
        for name in ('apple.txt', 'pear.txt', 'build.tmp', '.gitignore'):
            (folder / name).write_text(name)
        self.panel.set_root_path(str(folder))
        self._wait_loaded(str(folder))
        self.panel.set_project_filters(['*.tmp'])
        def index(name):
            return self.panel._proxy.mapFromSource(self.panel.model.index(str(folder / name)))
        self.assertFalse(index('build.tmp').isValid())
        self.panel.set_show_hidden(True)
        self.assertTrue(index('.gitignore').isValid())

        tree = self.panel.tree_view
        def click(name, double=False):
            tree.scrollTo(index(name))
            self.app.processEvents()
            # The proxy may reorder rows while pending directory updates run.
            idx = index(name)
            pos = tree.visualRect(idx).center()
            self.assertEqual(tree.indexAt(pos), idx)
            method = QTest.mouseDClick if double else QTest.mouseClick
            method(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
            self.app.processEvents()

        with patch('app_config.update_config'):
            self.panel.set_single_preview(True)
            click('apple.txt')
            click('pear.txt')
            self.assertEqual(pane._tab_paths(), [str(folder / 'pear.txt')])
            click('pear.txt', double=True)
            click('apple.txt')
            self.assertEqual(len(pane._tab_paths()), 2)
            self.panel.set_single_preview(False)
            click('pear.txt')
            self.assertEqual(pane.get_current_file(), str(folder / 'apple.txt'))
        self.panel.set_root_path(self.tmp)
        self.assertNotIn('*.tmp', self.panel.project_filters)
        self.panel.set_root_path(str(folder))
        self.assertIn('*.tmp', self.panel.project_filters)

    def test_double_click_toggles_loaded_folder(self):
        # 预热：第一下双击 Qt 可能因 pressedIndex 未就绪而当成单击，
        # 最多两下把目录弄到展开态并装载子项
        for _ in range(2):
            if self._dblclick():
                break
        self.assertTrue(self.panel.tree_view.isExpanded(self._sub_index()))
        self._wait_loaded(self.sub)
        # 子项已装载后双击：必须收起（修复前 Qt 自带的双击展开会再把它掀开）
        self.assertFalse(self._dblclick(), "double-click should collapse")
        # 再双击：又能展开
        self.assertTrue(self._dblclick(), "double-click should expand again")
        self.assertFalse(self._dblclick(), "double-click should collapse again")

if __name__ == '__main__':
    unittest.main()
