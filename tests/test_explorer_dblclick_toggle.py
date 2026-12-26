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

    def test_new_search_immediately_retires_old_results(self):
        from unittest.mock import patch
        for method in ('app_config.update_config', 'app_config.update_config_with'):
            config_write = patch(method)
            config_write.start()
            self.addCleanup(config_write.stop)
        panel = self.panel
        panel.search_edit.setText('child')
        hit = (os.path.join(self.sub, 'child.txt'), False, 'subdir/child.txt', None, None)
        for change in (lambda: panel.search_edit.setText('pear'),
                       lambda: panel.search_mode_btn.setChecked(True),
                       lambda: panel.set_show_hidden(not panel.is_showing_hidden()),
                       lambda: panel.set_project_filters(['child.txt'])):
            previous = panel._search_gen
            panel._on_search_results(previous, [hit], False)
            change()
            panel._on_search_results(previous, [hit], False)
            self.assertGreater(panel._search_gen, previous)
            self.assertTrue(panel._search_timer.isActive())
            self.assertIsNone(panel.search_results.item(0).data(Qt.ItemDataRole.UserRole))
        previous = panel._search_gen
        panel.set_root_path(self.sub)
        panel._on_search_results(previous, [hit], False)
        self.assertFalse(panel._search_timer.isActive())
        self.assertEqual(panel.search_results.count(), 0)

    def test_selected_search_hit_opens_once_with_return(self):
        panel = self.panel
        path = os.path.join(self.sub, 'child.txt')
        panel._on_search_results(panel._search_gen, [(path, False, 'child.txt', 7, 'pear')], False)
        panel.search_results.show()
        panel.search_results.setCurrentRow(0)
        opened = []
        panel.file_edit_requested.connect(lambda p, line: opened.append((p, line)))
        QTest.keyClick(panel.search_results, Qt.Key.Key_Return)
        self.assertEqual(opened, [(path, 7)])

    def test_empty_truncated_search_reports_incomplete_scan(self):
        from i18n import t
        panel = self.panel
        panel._on_search_results(panel._search_gen, [], True)
        self.assertEqual(panel.search_results.item(0).text(), t('search.incomplete', count=0))

    def test_query_change_stops_silent_content_search_process(self):
        import subprocess
        import threading
        from unittest.mock import patch
        panel = self.panel
        started = threading.Event()
        launch = subprocess.Popen
        children = []

        def start_silent_process(_cmd, **kwargs):
            proc = launch([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)
            children.append(proc)
            started.set()
            return proc

        panel.search_edit.setText('pear')
        panel._search_timer.stop()
        with patch('explorer_widget.subprocess.Popen', side_effect=start_silent_process):
            worker = threading.Thread(target=panel._run_content_search_rg,
                                      args=(panel._search_gen, self.tmp, ['pear'], False, 'rg'))
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                panel.search_edit.clear()
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertIsNotNone(children[0].returncode)
            finally:
                for proc in children:
                    proc.kill()
                worker.join(3)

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

    @unittest.skipUnless(shutil.which('rg'), 'ripgrep not installed')
    def test_both_search_engines_skip_build_directories_with_hidden_files_off(self):
        from pathlib import Path
        root = Path(self.tmp) / 'build' / 'catalog'
        root.mkdir(parents=True)
        (root / 'build').mkdir()
        (root / 'build' / 'copy.txt').write_text('kiwi')
        (root / 'kiwi.txt').write_text('kiwi')
        panel = self.panel
        hits = []
        panel._search_result_signal.connect(lambda gen, rows, cut: hits.append([r[2] for r in rows]))
        panel._run_content_search_py(panel._search_gen, str(root), ['kiwi'], False)
        self.assertTrue(panel._run_content_search_rg(panel._search_gen, str(root), ['kiwi'], False, shutil.which('rg')))
        self.assertEqual(hits, [['kiwi.txt'], ['kiwi.txt']])

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS Finder hidden flag')
    def test_hidden_flag_and_dotfiles_in_tree_and_search(self):
        import stat
        from pathlib import Path

        root = Path(self.tmp)
        flagged_dir = root / 'drafts'
        flagged_dir.mkdir()
        names = ['visible-sample', '.dot-sample', 'flagged-sample', 'drafts/nested-sample']
        for name in names:
            (root / name).write_text('sample')
        for path in (flagged_dir, root / 'flagged-sample'):
            os.chflags(path, stat.UF_HIDDEN)

        hits = []
        panel = self.panel
        panel._search_result_signal.connect(lambda gen, rows, cut: hits.append(sorted(r[2] for r in rows)))
        for show in (False, True, False, True, False):
            panel.set_show_hidden(show)
            for name in ('.dot-sample', 'flagged-sample', 'drafts'):
                index = panel.model.index(str(root / name))
                self.assertTrue(index.isValid())
                self.assertEqual(panel._proxy.mapFromSource(index).isValid(), show)
            expected = sorted(names) if show else ['visible-sample']
            gen = panel._search_gen
            hits.clear()
            panel._run_search(gen, self.tmp, ['sample'], show)
            panel._run_content_search_py(gen, self.tmp, ['sample'], show)
            self.assertEqual(hits, [expected, expected])
            if rg := shutil.which('rg'):
                self.assertTrue(panel._run_content_search_rg(gen, self.tmp, ['sample'], show, rg))
                self.assertEqual(hits[-1], expected)

    @unittest.skipUnless(os.name == 'posix' and shutil.which('rg'), 'requires POSIX filenames and ripgrep')
    def test_rg_keeps_full_filename_with_newlines(self):
        from pathlib import Path
        name = 'green\rpear\nnotes.txt'
        (Path(self.tmp) / name).write_text('kiwi\nkiwi')
        panel = self.panel
        rows = []
        panel._search_result_signal.connect(lambda gen, hits, cut: rows.extend(hits))
        self.assertTrue(panel._run_content_search_rg(panel._search_gen, self.tmp, ['kiwi'], False, shutil.which('rg')))
        self.assertEqual([(r[0], r[3]) for r in rows], [(os.path.join(self.tmp, name), n) for n in (1, 2)])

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

    def test_large_html_skips_preview_and_opens_with_system_on_activation(self):
        from pathlib import Path
        from unittest.mock import patch
        from PyQt6.QtCore import QUrl
        from PyQt6.QtWidgets import QListWidgetItem
        from file_editor import _MAX_TEXT_FILE_BYTES

        path = Path(self.tmp) / 'garden-catalog.HTML'
        with path.open('wb') as stream:
            stream.write(b'<html>' + b' ' * 8192)
            stream.truncate(_MAX_TEXT_FILE_BYTES)
        panel = self.panel
        self.assertTrue(panel._editor_can_display(str(path)))
        with path.open('ab') as stream:
            stream.write(b' ')
        panel.single_preview = True
        index = panel._proxy.mapFromSource(panel.model.index(str(path)))
        self.assertTrue(index.isValid())
        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, (str(path), False, 3))
        requests = []
        panel.file_preview_requested.connect(lambda *args: requests.append(args))
        panel.file_edit_requested.connect(lambda *args: requests.append(args))
        with patch('explorer_widget.QDesktopServices.openUrl', return_value=True) as launch:
            panel._preview_clicked(index)
            panel._preview_search_result(item)
            launch.assert_not_called()
            for activate, target in ((panel._on_double_click, index), (panel._open_search_result, item)):
                activate(target)
                launch.assert_called_once_with(QUrl.fromLocalFile(str(path)))
                launch.reset_mock()
        self.assertEqual(requests, [])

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
            self.assertEqual(list(map(Path, pane._tab_paths())), [folder / 'pear.txt'])
            click('pear.txt', double=True)
            click('apple.txt')
            self.assertEqual(len(pane._tab_paths()), 2)
            self.panel.set_single_preview(False)
            click('pear.txt')
            self.assertEqual(Path(pane.get_current_file()), folder / 'apple.txt')
        self.panel.set_root_path(self.tmp)
        self.assertNotIn('*.tmp', self.panel.project_filters)
        self.panel.set_root_path(str(folder))
        self.assertIn('*.tmp', self.panel.project_filters)

    def test_shift_double_click_opens_only_clicked_file_in_tree_and_search(self):
        from pathlib import Path
        from unittest.mock import patch

        panel = self.panel
        panel.single_preview = True
        folder = Path(self.tmp) / 'recipes'
        folder.mkdir()
        for name in ('apple.txt', 'bread.txt', 'tea #1.html'):
            (folder / name).write_text(name)
        panel.set_root_path(str(folder))
        self._wait_loaded(str(folder))
        tree = panel.tree_view
        target = str(folder / 'tea #1.html')
        opened = []
        panel.file_preview_requested.connect(lambda path, line: opened.append(path))
        panel.file_edit_requested.connect(lambda path, line: opened.append(path))
        left = Qt.MouseButton.LeftButton
        shift = Qt.KeyboardModifier.ShiftModifier
        for _ in range(100):
            if tree.model().rowCount(tree.rootIndex()) == 3:
                break
            QTest.qWait(10)
        tree.setCurrentIndex(tree.model().index(0, 0, tree.rootIndex()))
        index = panel._proxy.mapFromSource(panel.model.index(target))
        pos = tree.visualRect(index).center()
        self.assertEqual(tree.indexAt(pos), index)
        def check_launch():
            launch.assert_called_once()
            url, = launch.call_args.args
            self.assertTrue(url.isLocalFile())
            self.assertFalse(url.hasFragment())
            self.assertEqual(Path(url.toLocalFile()), Path(target))

        with patch('explorer_widget.QDesktopServices.openUrl', return_value=True) as launch:
            QTest.mouseClick(tree.viewport(), left, shift, pos)
            self.assertEqual(len(tree.selectionModel().selectedRows()), 3)
            launch.assert_not_called()
            QTest.mouseDClick(tree.viewport(), left, shift, pos)
            launch.assert_not_called()
            with patch.object(QApplication, 'queryKeyboardModifiers', return_value=shift) as keys:
                QTest.mouseRelease(tree.viewport(), left, shift, pos)
                QTest.qWait(60)
                launch.assert_not_called()
                keys.return_value = Qt.KeyboardModifier.NoModifier
                QTest.qWait(80)
            check_launch()
            self.assertFalse(tree._rename_timer.isActive())
            launch.reset_mock()
            # A new click cancels a deferred launch and keeps its own release.
            QTest.mouseClick(tree.viewport(), left, shift, pos)
            QTest.mouseDClick(tree.viewport(), left, shift, pos)
            QTest.mouseRelease(tree.viewport(), left, shift, pos)
            QTest.mouseClick(tree.viewport(), left, Qt.KeyboardModifier.NoModifier, pos)
            QTest.qWait(80)
            launch.assert_not_called()
            self.assertEqual(list(map(Path, opened)), [Path(target)])
            opened.clear()
            panel._on_search_results(panel._search_gen, [(target, False, 'tea #1.html', 8, 'tea')], False)
            results = panel.search_results
            tree.hide()
            results.show()
            self.app.processEvents()
            pos = results.visualItemRect(results.item(0)).center()
            QTest.mouseClick(results.viewport(), left, shift, pos)
            QTest.mouseDClick(results.viewport(), left, shift, pos)
            launch.assert_not_called()
            # Releasing Shift first must not turn the final mouse-up into a preview.
            QTest.mouseRelease(results.viewport(), left, Qt.KeyboardModifier.NoModifier, pos)
            QTest.qWait(80)
            check_launch()
            self.assertEqual(opened, [])

    def test_shift_double_click_cancel_on_switch_and_retry_with_default_app(self):
        from pathlib import Path
        from unittest.mock import patch
        from explorer_widget import _default_app_label

        panel = self.panel
        panel.single_preview = True
        folder = Path(self.tmp) / 'garden'
        folder.mkdir()
        target = folder / '花园 50% #1.html'
        target.write_text('<button>Grow</button>')
        panel.set_root_path(str(folder))
        self._wait_loaded(str(folder))
        tree = panel.tree_view
        for _ in range(150):
            index = panel._proxy.mapFromSource(panel.model.index(str(target)))
            if index.isValid() and tree.visualRect(index).isValid():
                break
            QTest.qWait(10)
        pos = tree.visualRect(index).center()
        self.assertTrue(index.isValid())
        self.assertEqual(tree.indexAt(pos), index)
        left = Qt.MouseButton.LeftButton
        shift = Qt.KeyboardModifier.ShiftModifier
        plain = Qt.KeyboardModifier.NoModifier

        def gesture():
            QTest.mouseClick(tree.viewport(), left, shift, pos)
            QTest.mouseDClick(tree.viewport(), left, shift, pos)
            QTest.mouseRelease(tree.viewport(), left, shift, pos)

        with patch('explorer_widget.QDesktopServices.openUrl', return_value=True) as launch, \
                patch('explorer_widget.QMessageBox.warning') as warning, \
                patch.object(QApplication, 'queryKeyboardModifiers', return_value=shift) as keys:
            gesture()
            self.app.sendEvent(panel, QEvent(QEvent.Type.WindowDeactivate))
            keys.return_value = plain
            QTest.qWait(90)
            launch.assert_not_called()
            self.app.sendEvent(panel, QEvent(QEvent.Type.WindowActivate))
            menu = panel._build_context_menu(pos)
            next(a for a in menu.actions() if a.text() == _default_app_label()).trigger()
            launch.assert_called_once()
            url = launch.call_args.args[0]
            self.assertEqual(Path(url.toLocalFile()), target)
            self.assertFalse(url.hasFragment())
            for success in (False, True, True):
                launch.reset_mock()
                launch.return_value = success
                gesture()
                for _ in range(100):
                    if launch.called:
                        break
                    QTest.qWait(10)
                launch.assert_called_once_with(url)
                warning.assert_called_once()
            launch.reset_mock()
            gesture()
            panel.shutdown()
            QTest.qWait(90)
            launch.assert_not_called()

    def test_shift_double_click_folder_still_expands(self):
        from unittest.mock import patch
        tree = self.panel.tree_view
        self.panel._dblclick_enter = False
        pos = tree.visualRect(self._sub_index()).center()
        with patch.object(self.panel, '_open_file') as launch:
            for click in (QTest.mouseClick, QTest.mouseDClick):
                click(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, pos)
            launch.assert_not_called()
            self.assertTrue(tree.isExpanded(self._sub_index()))

    def test_double_click_toggles_loaded_folder(self):
        self.panel._dblclick_enter = False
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
