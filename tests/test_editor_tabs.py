# -*- coding: utf-8 -*-
"""编辑窗格内文件标签（与终端标签同型）的行为测试。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_editor_tabs.py -v
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication
from message_box import MessageBox as QMessageBox


def _shutdown_panes(panes, app):
    """销毁窗格前先停掉文件监视与各类定时器，再彻底消化 DeferredDelete。

    否则 tearDown 随后删除临时目录时，QFileSystemWatcher 会在半销毁的
    窗格上触发 _handle_external_change（内含模态弹窗）——CI 上表现为
    Windows 堆损坏崩溃 / 各平台测试进程挂死（v1.17.7 首次打 tag 实翻）。
    """
    from PyQt6.QtCore import QEvent
    for pane in panes:
        try:
            pane._stop_watching()
            pane._autosave_timer.stop()
            timer = getattr(pane, '_external_change_timer', None)
            if timer is not None:
                timer.stop()
            pane.deleteLater()
        except RuntimeError:
            pass  # 窗格已被销毁
    for _ in range(5):
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from file_editor import FileEditorWidget
        self.pane = FileEditorWidget(theme={})
        self.pane.resize(800, 600)
        self._tmp = tempfile.TemporaryDirectory()
        backup_dir = patch("file_editor._AUTOSAVE_DIR", str(Path(self._tmp.name) / "recovery"))
        backup_dir.start()
        self.addCleanup(backup_dir.stop)
        self.a = str(Path(self._tmp.name) / 'a.txt')
        self.b = str(Path(self._tmp.name) / 'b.txt')
        Path(self.a).write_text('content-a', encoding='utf-8')
        Path(self.b).write_text('content-b', encoding='utf-8')

    def tearDown(self):
        _shutdown_panes([self.pane], self.app)
        self._tmp.cleanup()

    def _paths(self):
        return self.pane._tab_paths()


class TestEditorFileTabs(_Base):
    def test_open_files_creates_tabs(self):
        p = self.pane
        self.assertTrue(p.open_file(self.a))
        self.assertEqual(self._paths(), [self.a])
        self.assertFalse(p.tab_bar.isVisible(), "单文件不显示标签条")
        self.assertTrue(p.open_file(self.b))
        self.assertEqual(self._paths(), [self.a, self.b])
        self.assertEqual(p.tab_bar.currentIndex(), 1)
        self.assertEqual(p.get_current_file(), self.b)

    def test_reopen_existing_no_duplicate(self):
        p = self.pane
        p.open_file(self.a)
        p.open_file(self.b)
        p.open_file(self.a)
        self.assertEqual(self._paths(), [self.a, self.b])
        self.assertEqual(p.tab_bar.currentIndex(), 0)
        self.assertEqual(p.get_current_file(), self.a)

    def test_switch_tab_loads_file(self):
        p = self.pane
        p.open_file(self.a)
        p.open_file(self.b)
        p.tab_bar.setCurrentIndex(0)   # 模拟点击 a 的标签
        self.assertEqual(p.get_current_file(), self.a)
        self.assertEqual(p.editor.toPlainText(), 'content-a')

    def test_close_current_tab_switches_to_neighbor(self):
        p = self.pane
        closed = []
        p.editor_closed.connect(lambda: closed.append(1))
        p.open_file(self.a)
        p.open_file(self.b)
        p._close_editor()   # 关当前(b) → 切到 a，窗格保留
        self.assertEqual(self._paths(), [self.a])
        self.assertEqual(p.get_current_file(), self.a)
        self.assertEqual(p.editor.toPlainText(), 'content-a')
        self.assertEqual(closed, [], "多标签关闭不应触发窗格关闭")

    def test_close_last_tab_closes_pane(self):
        p = self.pane
        closed = []
        p.editor_closed.connect(lambda: closed.append(1))
        p.open_file(self.a)
        p._close_editor()
        self.assertEqual(self._paths(), [])
        self.assertIsNone(p.get_current_file())
        self.assertEqual(closed, [1], "最后一个标签应走原有关闭窗格路径")

    def test_close_noncurrent_tab_keeps_current(self):
        p = self.pane
        p.open_file(self.a)
        p.open_file(self.b)
        p._on_file_tab_close_requested(0)   # 关掉非当前的 a
        self.assertEqual(self._paths(), [self.b])
        self.assertEqual(p.get_current_file(), self.b)
        self.assertEqual(p.editor.toPlainText(), 'content-b')

    def test_two_dirty_files_keep_text_cursor_and_undo(self):
        p = self.pane
        with patch.object(QMessageBox, 'question') as prompt:
            for path, text in ((self.a, 'apple'), (self.b, 'pear')):
                p.open_file(path)
                p.editor.insertPlainText(text)
            for index, text in enumerate(('apple', 'pear')):
                p.tab_bar.setCurrentIndex(index)
                self.assertTrue(p.editor.toPlainText().startswith(text))
                self.assertEqual(p.editor.textCursor().position(), len(text))
                p.editor.undo()
                self.assertFalse(p.is_modified())
            prompt.assert_not_called()

    def test_cancel_close_dirty_background_tab(self):
        p = self.pane
        p.open_file(self.a)
        p.editor.insertPlainText('pear')
        p.open_file(self.b)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Cancel):
            p._on_file_tab_close_requested(0)
        self.assertEqual(self._paths(), [self.a, self.b])
        self.assertTrue(p.editor.toPlainText().startswith('pear'))

    def test_preview_replacement_and_pinning(self):
        p = self.pane
        p.open_from_explorer(self.a, preview=True)
        p.open_from_explorer(self.b, preview=True)
        self.assertEqual(self._paths(), [self.b])
        p.editor.insertPlainText('pear')
        p.open_from_explorer(self.a, preview=True)
        self.assertEqual(self._paths(), [self.b, self.a])
        p.open_from_explorer(self.a)
        self.assertIsNone(p._preview_path)

    def test_background_edit_survives_rename_delete_and_recovery(self):
        p = self.pane
        with patch('file_editor._AUTOSAVE_DIR', str(Path(self._tmp.name) / 'recovery')):
            p.open_file(self.a)
            p.editor.insertPlainText('apple')
            p.open_file(self.b)
            target = str(Path(self._tmp.name) / 'renamed.txt')
            Path(self.a).rename(target)
            p._apply_path_renamed(self.a, target)
            self.assertFalse(Path(p._backup_paths(self.a)[0]).exists())
            self.assertTrue(Path(p._backup_paths(target)[0]).exists())
            Path(target).unlink()
            p._apply_path_deleted(target)
            self.assertTrue(p.open_file(target))
            self.assertTrue(p.is_modified())
            with patch.object(p, '_missing_file_choice', return_value=QMessageBox.StandardButton.Yes):
                self.assertTrue(p.save_file())
            self.assertTrue(Path(target).read_text().startswith('apple'))

    def test_vanished_clean_preview_returns_to_pinned_draft(self):
        p = self.pane
        p.open_file(self.a)
        p.editor.insertPlainText('draft ')
        p.open_from_explorer(self.b, preview=True)
        Path(self.b).unlink()
        with patch.object(QMessageBox, 'warning') as warning:
            p._handle_external_change()
            warning.assert_not_called()
        self.assertEqual(self._paths(), [self.a])
        self.assertEqual(p.get_current_file(), self.a)
        self.assertTrue(p.is_modified())

    def test_close_skips_an_unreadable_neighbor(self):
        from PyQt6.QtGui import QImage
        p = self.pane
        image_path = str(Path(self._tmp.name) / 'cover.png')
        cover = QImage(2, 2, QImage.Format.Format_RGB32)
        cover.fill(0)
        self.assertTrue(cover.save(image_path))
        p.open_file(self.a)
        p.editor.insertPlainText('draft ')
        p.open_file(image_path)
        p.open_file(self.b)
        Path(image_path).unlink()
        with patch.object(QMessageBox, 'warning'):
            p._close_editor()
        self.assertEqual(p.get_current_file(), self.a)
        self.assertEqual(self._paths(), [self.a])
        self.assertTrue(p.editor.toPlainText().startswith('draft '))

    def test_rename_keeps_dirty_badge_and_close_keeps_active_file(self):
        p = self.pane
        p.open_file(self.a)
        p.editor.insertPlainText('draft ')
        p.open_file(self.b)
        other = str(Path(self._tmp.name) / 'other.txt')
        Path(other).write_text('other')
        p.open_file(other)
        renamed = str(Path(self._tmp.name) / 'pear.txt')
        Path(self.a).rename(renamed)
        p._apply_path_renamed(self.a, renamed)
        self.assertIn('●', p.tab_bar.tabText(0))
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Save):
            p._on_file_tab_close_requested(0)
        self.assertEqual(p.get_current_file(), other)
        self.assertTrue(Path(renamed).read_text().startswith('draft '))

    def test_file_disappearing_during_open_preserves_active_draft(self):
        p = self.pane
        p.open_file(self.a)
        p.editor.insertPlainText('draft ')
        with patch('file_editor.os.path.getsize', side_effect=FileNotFoundError), patch.object(QMessageBox, 'warning'):
            self.assertFalse(p.open_from_explorer(self.b, preview=True))
        self.assertTrue(p.is_modified())
        self.assertEqual(self._paths(), [self.a])

    def test_save_as_retargets_tab(self):
        from PyQt6.QtWidgets import QFileDialog
        p = self.pane
        p.open_file(self.a)
        p.open_file(self.b)
        c = str(Path(self._tmp.name) / 'c.txt')
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(c, '')):
            self.assertTrue(p.save_file_as())
        self.assertEqual(self._paths(), [self.a, c])
        self.assertEqual(p.get_current_file(), c)
        self.assertEqual(p.tab_bar.tabText(1), 'c.txt')

    def test_tab_reorder_keeps_binding(self):
        p = self.pane
        p.open_file(self.a)
        p.open_file(self.b)
        p.tab_bar.moveTab(1, 0)    # b 挪到最前（tabData 跟随标签）
        self.assertEqual(self._paths(), [self.b, self.a])
        p.tab_bar.setCurrentIndex(1)
        self.assertEqual(p.get_current_file(), self.a)


class TestEditorAreaWithTabs(unittest.TestCase):
    """EditorArea 集成：Explorer 打开文件落到活动窗格的标签；分屏互不影响。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from file_editor import EditorArea
        self.area = EditorArea(theme={})
        self.area.resize(1000, 700)
        self._tmp = tempfile.TemporaryDirectory()
        backup_dir = patch("file_editor._AUTOSAVE_DIR", str(Path(self._tmp.name) / "recovery"))
        backup_dir.start()
        self.addCleanup(backup_dir.stop)
        self.a = str(Path(self._tmp.name) / 'a.txt')
        self.b = str(Path(self._tmp.name) / 'b.txt')
        Path(self.a).write_text('aa', encoding='utf-8')
        Path(self.b).write_text('bb', encoding='utf-8')

    def tearDown(self):
        _shutdown_panes(list(self.area.panes), self.app)
        self.area.deleteLater()
        self.app.processEvents()
        self._tmp.cleanup()

    def test_open_in_active_accumulates_tabs(self):
        area = self.area
        area.open_file_in_active(self.a)
        area.open_file_in_active(self.b)
        pane = area.active_pane
        self.assertEqual(pane._tab_paths(), [self.a, self.b])

    def test_autosave_all_including_dirty_background(self):
        pane = self.area.active_pane
        self.area.set_auto_save_enabled(True)
        for path in (self.a, self.b):
            pane.open_file(path)
            pane.editor.insertPlainText('pear')
        self.assertTrue(self.area.has_unsaved())
        self.assertEqual(self.area.auto_save_all_dirty(), 2)
        self.assertFalse(self.area.has_unsaved())
        self.assertEqual(pane.get_current_file(), self.b)
        for path in (self.a, self.b):
            self.assertTrue(Path(path).read_text().startswith('pear'))

    def test_automatic_save_during_discard_dialog_preserves_disk(self):
        pane = self.area.active_pane
        self.area.set_auto_save_enabled(True)
        for path in (self.a, self.b):
            pane.open_file(path)
            pane.editor.insertPlainText('draft ')
        def discard(*args):
            self.assertEqual(self.area.auto_save_all_dirty(), 0)
            return QMessageBox.StandardButton.Discard
        with patch.object(QMessageBox, 'question', side_effect=discard):
            pane._close_editor()
        self.assertEqual(Path(self.b).read_text(), 'bb')
        self.assertEqual(Path(self.a).read_text(), 'aa')
        self.assertTrue(pane.is_modified())
        self.assertEqual(self.area.auto_save_all_dirty(), 1)


    def test_external_change_blocks_only_conflicting_background_save(self):
        pane = self.area.active_pane
        self.area.set_auto_save_enabled(True)
        for path in (self.a, self.b):
            pane.open_file(path)
            pane.editor.insertPlainText('apple')
        Path(self.a).write_text('external')
        self.assertEqual(self.area.auto_save_all_dirty(), 1)
        self.assertEqual(Path(self.a).read_text(), 'external')
        self.assertTrue(self.area.has_unsaved())
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Cancel):
            self.assertFalse(self.area.prompt_save_all())
        self.assertTrue(pane.editor.toPlainText().startswith('apple'))

    def test_mixed_endings_protected_in_cloned_draft_and_background(self):
        from PyQt6.QtCore import Qt
        raw = b'pear\r\napple\n'
        Path(self.a).write_bytes(raw)
        left = self.area.active_pane
        left.open_file(self.a)
        left.editor.insertPlainText('draft ')
        self.area.split_pane(left, Qt.Orientation.Horizontal)
        right = self.area.active_pane
        self.assertFalse(right.save_file(silent=True))
        self.assertEqual(right.status.eol.text(), 'LF/CRLF')
        right.open_file(self.b)
        self.assertEqual(right._save_background_documents(), 0)
        self.assertEqual(Path(self.a).read_bytes(), raw)
        right.open_file(self.a)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            self.assertTrue(right.save_file())
        self.assertEqual(right.status.eol.text(), 'LF')
        self.assertEqual(Path(self.a).read_bytes(), b'draft pear\napple\n')
        self.assertFalse(left.save_file(silent=True))

    def test_save_as_mixed_can_cancel_without_retargeting(self):
        from PyQt6.QtWidgets import QFileDialog
        Path(self.a).write_bytes(b'pear\r\napple\n')
        target = str(Path(self._tmp.name) / 'fruit.md')
        pane = self.area.active_pane
        pane.open_file(self.a)
        pane.editor.insertPlainText('draft ')
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(target, '')), \
                patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
            self.assertFalse(pane.save_file_as())
        self.assertFalse(Path(target).exists())
        self.assertEqual(pane.get_current_file(), self.a)
        self.assertTrue(pane.is_modified())

    def test_split_drafts_have_independent_recovery(self):
        from PyQt6.QtCore import Qt
        import json

        left = self.area.active_pane
        left.open_file(self.a)
        left.editor.insertPlainText('draft ')
        left._autosave_tick()
        with patch.object(QMessageBox, 'question') as question:
            self.area.split_pane(left, Qt.Orientation.Horizontal)
            question.assert_not_called()
        right = self.area.active_pane
        self.assertEqual(right.editor.toPlainText(), left.editor.toPlainText())
        right.editor.insertPlainText('second ')
        right._autosave_tick()
        backups = [Path(pane._backup_paths()[0]) for pane in (left, right)]
        self.assertNotEqual(*backups)
        for backup, pane in zip(backups, (left, right)):
            self.assertEqual(json.loads(backup.read_text().split('\n', 1)[1])['content'],
                             pane.editor.toPlainText())
        self.assertTrue(right.save_file())
        self.assertTrue(backups[0].exists())
        self.assertFalse(backups[1].exists())
        self.assertFalse(left.save_file(silent=True))

    def test_external_reload_keeps_preview_replaceable(self):
        pane = self.area.active_pane
        pane.open_from_explorer(self.a, preview=True)
        Path(self.a).write_text('revised')
        pane._handle_external_change()
        self.assertEqual(pane.editor.toPlainText(), 'revised')
        pane.open_from_explorer(self.b, preview=True)
        self.assertEqual(pane._tab_paths(), [self.b])

    def test_external_eol_only_change_is_preserved_on_save(self):
        pane = self.area.active_pane
        Path(self.a).write_bytes(b'first\nsecond\n')
        pane.open_file(self.a)
        Path(self.a).write_bytes(b'first\r\nsecond\r\n')
        pane._handle_external_change()
        pane.editor.insertPlainText('draft ')
        self.assertTrue(pane.save_file())
        self.assertEqual(Path(self.a).read_bytes(), b'draft first\r\nsecond\r\n')

    def test_image_preview_follows_atomic_replacement(self):
        from PyQt6.QtGui import QImage, QColor
        from file_persistence import _replace_file
        pane = self.area.active_pane
        path = Path(self._tmp.name) / 'cover.png'
        for color in ('red', 'blue', 'green'):
            image = QImage(5, 5, QImage.Format.Format_RGB32)
            image.fill(QColor(color))
            replacement = path.with_name('new.png')
            self.assertTrue(image.save(str(replacement)))
            # Exercise the same atomic replacement and bounded Windows sharing
            # retries as a save. A persistent lock still fails this test.
            _replace_file(replacement, path)
            if color == 'red':
                pane.open_from_explorer(str(path), preview=True)
            else:
                pane._handle_external_change()
            self.assertEqual(pane._image_pixmap.toImage().pixelColor(1, 1), QColor(color))
            self.assertEqual(pane._preview_path, str(path))

    def test_split_pane_starts_with_single_tab(self):
        from PyQt6.QtCore import Qt
        area = self.area
        area.open_file_in_active(self.a)
        area.open_file_in_active(self.b)
        pane = area.active_pane
        area.split_pane(pane, Qt.Orientation.Horizontal)
        new_pane = area.active_pane
        self.assertIsNot(new_pane, pane)
        # 新窗格复制当前文件，且只带一个标签；原窗格标签不受影响
        self.assertEqual(new_pane._tab_paths(), [self.b])
        self.assertEqual(pane._tab_paths(), [self.a, self.b])


if __name__ == '__main__':
    unittest.main()


class TestTabContextMenu(_Base):
    """标签右键菜单：关闭 / 关闭其他 / 关闭左侧 / 关闭右侧。

    批量关闭按**路径**做，不按索引 —— 每关掉一个，后面的索引就往前挪，
    按索引删必然错位关错文件。
    """

    def _four_files(self):
        paths = []
        for name in ("t0.txt", "t1.txt", "t2.txt", "t3.txt"):
            p = str(Path(self._tmp.name) / name)
            Path(p).write_text(name, encoding='utf-8')
            paths.append(p)
        for p_ in paths:
            self.pane.open_file(p_)
            self.app.processEvents()
        return paths

    def _menu_actions(self, tab_index):
        """在第 tab_index 个标签上模拟右键，返回 {动作文案: QAction}。

        exec 会阻塞，所以把它替成"记下菜单、返回 None"。
        """
        from PyQt6.QtGui import QContextMenuEvent
        from PyQt6.QtWidgets import QMenu

        seen = {}

        def fake_exec(menu, *a, **k):
            seen["menu"] = menu
            seen["actions"] = {act.text(): act for act in menu.actions()}
            return None
        with patch.object(QMenu, "exec", fake_exec):
            bar = self.pane.tab_bar
            rect = bar.tabRect(tab_index)
            ev = QContextMenuEvent(QContextMenuEvent.Reason.Mouse,
                                   rect.center(),
                                   bar.mapToGlobal(rect.center()))
            bar.contextMenuEvent(ev)
        return seen.get("actions", {}), seen.get("menu")

    def _trigger(self, tab_index, key):
        """真按下菜单里的某一项（不是直接调内部方法）。"""
        from i18n import t
        from PyQt6.QtWidgets import QMenu
        label = t(key)

        def fake_exec(menu, *a, **k):
            for act in menu.actions():
                if act.text() == label:
                    return act
            return None
        with patch.object(QMenu, "exec", fake_exec):
            from PyQt6.QtGui import QContextMenuEvent
            bar = self.pane.tab_bar
            rect = bar.tabRect(tab_index)
            ev = QContextMenuEvent(QContextMenuEvent.Reason.Mouse,
                                   rect.center(),
                                   bar.mapToGlobal(rect.center()))
            bar.contextMenuEvent(ev)
        self.app.processEvents()

    def test_reveal_uses_clicked_tab_and_skips_remote_paths(self):
        from i18n import t
        paths = self._four_files()
        seen = []
        self.pane.reveal_requested.connect(seen.append)
        actions, menu = self._menu_actions(1)
        actions[t('editor.reveal_tree')].trigger()
        self.assertEqual(seen, [paths[1]])
        self.assertEqual(self.pane.get_current_file(), paths[-1])
        self.assertEqual(self._paths(), paths)
        self.pane.set_remote_location(paths[1], 'demo', '/garden/maple.txt')
        self.assertNotIn(t('editor.reveal_tree'), self._menu_actions(1)[0])

    def test_close_others_keeps_only_the_clicked_tab(self):
        paths = self._four_files()
        self._trigger(1, "tab.close_others")
        self.assertEqual(self._paths(), [paths[1]])

    def test_close_to_the_left(self):
        paths = self._four_files()
        self._trigger(2, "tab.close_left")
        self.assertEqual(self._paths(), paths[2:])

    def test_close_to_the_right(self):
        paths = self._four_files()
        self._trigger(1, "tab.close_right")
        self.assertEqual(self._paths(), paths[:2])

    def test_close_single_tab(self):
        paths = self._four_files()
        self._trigger(0, "tab.close")
        self.assertEqual(self._paths(), paths[1:])

    def test_closing_left_of_the_first_tab_is_disabled(self):
        self._four_files()
        actions, _menu = self._menu_actions(0)
        from i18n import t
        self.assertFalse(actions[t("tab.close_left")].isEnabled(),
                         "第一个标签左边没东西可关")
        self.assertTrue(actions[t("tab.close_right")].isEnabled())

    def test_close_others_survives_index_shifting(self):
        """关掉 3 个的过程中索引一直在挪：按路径做才不会关错。"""
        paths = self._four_files()
        self._trigger(3, "tab.close_others")
        self.assertEqual(self._paths(), [paths[3]])
        self.assertEqual(self.pane._current_file, paths[3])
