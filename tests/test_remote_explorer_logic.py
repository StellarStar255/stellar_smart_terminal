"""remote_explorer 纯逻辑单元测试（不依赖真实 SSH）：

- _TransferRateTracker：滑动窗口速率 / 全程平均 ETA / 按 key 重置
- _fmt_size / _fmt_rate / _fmt_eta 格式化边界
- _looks_like_disconnect 断线文案判定（驱动一键重连提示）
- _sorted_entries / _visible_entries：目录置顶 + 各排序键 + 隐藏文件过滤
- _entries_fingerprint：自动刷新的变更指纹
- _editor_cache_path：别名净化 + 远端路径映射到稳定 temp 目录
- _upload_local_dir：本地目录递归上传的 os.sep→posix 路径映射（假 session）
- set_sort：非法排序键回退 name + 持久化

    QT_QPA_PLATFORM=offscreen python3 -m unittest tests.test_remote_explorer_logic -v
"""
import os
import posixpath
import sys
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _make_entry(name, is_dir=False, size=0, mtime=0.0):
    from ssh_session import RemoteEntry
    return RemoteEntry(name=name, path="/x/" + name, is_dir=is_dir,
                       size=size, mtime=mtime)


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        # 配置读写经 app_config 单点；重定向到临时文件避免污染真实配置
        import app_config
        self._tmp_cfg = Path(tempfile.mkdtemp()) / "cfg.json"
        self._orig_get_path = app_config.get_config_path
        app_config.get_config_path = lambda: self._tmp_cfg

    def tearDown(self):
        import app_config
        app_config.get_config_path = self._orig_get_path

    def _panel(self):
        from PyQt6.QtCore import QEvent
        from remote_explorer_widget import RemoteExplorerPanel
        panel = RemoteExplorerPanel(theme={})

        def dispose():
            panel.close()
            panel.deleteLater()
            self.app.sendPostedEvents(panel, QEvent.Type.DeferredDelete)

        self.addCleanup(dispose)
        return panel


class TestRemoteSelection(_Base):
    def test_hover_preserves_selected_row_background(self):
        from PyQt6.QtCore import QRect
        from PyQt6.QtGui import QImage, QPainter
        from PyQt6.QtWidgets import QStyle, QStyleOptionViewItem, QTreeWidgetItem
        from themes import THEMES

        panel = self._panel()
        panel._hosts_list.clear()
        panel._hosts_list.addItem('Sample host')
        panel._tree.addTopLevelItem(QTreeWidgetItem(['Sample file']))
        state = QStyle.StateFlag
        for name in ('石墨灰', '午夜黑', '浅色'):
            theme = THEMES[name]
            panel.apply_theme(theme)
            for view in (panel._hosts_list, panel._tree):
                view.ensurePolished()
                option = QStyleOptionViewItem()
                option.initFrom(view)
                option.widget = view
                option.rect = QRect(0, 0, 160, 28)
                index = view.model().index(0, 0)
                for selected in (False, True):
                    with self.subTest(theme=name, view=type(view).__name__, selected=selected):
                        option.state = state.State_Enabled | state.State_Active | state.State_MouseOver
                        if selected:
                            option.state |= state.State_Selected
                        image = QImage(option.rect.size(), QImage.Format.Format_RGB32)
                        image.fill(0)
                        with QPainter(image) as painter:
                            view.itemDelegate().paint(painter, option, index)
                        expected = theme.get('file_list_selection', theme['accent']) if selected else theme['bg_hover']
                        self.assertEqual(image.pixelColor(150, 14).name(), expected)


class TestTransferRateTracker(_Base):
    """时间用假时钟推进，速率/ETA 可精确断言。"""

    def setUp(self):
        super().setUp()
        self._now = 0.0
        self._clock = mock.patch('time.monotonic', lambda: self._now)
        self._clock.start()

    def tearDown(self):
        self._clock.stop()
        super().tearDown()

    def _tracker(self):
        from remote_explorer_widget import _TransferRateTracker
        return _TransferRateTracker()

    def test_rate_needs_two_samples(self):
        tr = self._tracker()
        self.assertEqual(tr.rate(), 0.0)
        tr.update("f", 100)
        self.assertEqual(tr.rate(), 0.0)

    def test_rate_between_samples(self):
        tr = self._tracker()
        tr.update("f", 0)
        self._now = 1.0
        tr.update("f", 1000)
        self.assertAlmostEqual(tr.rate(), 1000.0)

    def test_window_trims_stale_samples(self):
        tr = self._tracker()
        # 前 2 秒没动，随后每秒 1000B：全程平均是 500B/s，
        # 但滑动窗口（2s）只看最近的加速段 → 1000B/s
        for ts, b in [(0, 0), (1, 0), (2, 0), (3, 1000), (4, 2000)]:
            self._now = float(ts)
            tr.update("f", b)
        self.assertAlmostEqual(tr.rate(), 1000.0)

    def test_key_change_resets(self):
        tr = self._tracker()
        tr.update("a", 5000)
        self._now = 1.0
        tr.update("b", 0)   # 换文件 → 窗口清空重来
        self.assertEqual(tr.rate(), 0.0)

    def test_eta_uses_overall_average(self):
        tr = self._tracker()
        tr.update("f", 0)
        self._now = 2.0
        tr.update("f", 1000)   # 平均 500B/s
        self.assertAlmostEqual(tr.eta_secs(1000, 3000), 4.0)

    def test_eta_none_when_unknown_or_done(self):
        tr = self._tracker()
        self.assertIsNone(tr.eta_secs(0, 100))          # 无采样
        tr.update("f", 50)
        self.assertIsNone(tr.eta_secs(50, 100))         # 时间未推进
        self.assertIsNone(tr.eta_secs(100, 100))        # 已完成
        self.assertIsNone(tr.eta_secs(50, 0))           # 总量未知


class TestFormatters(_Base):
    def _cls(self):
        from remote_explorer_widget import RemoteExplorerPanel
        return RemoteExplorerPanel

    def test_fmt_size_boundaries(self):
        P = self._cls()
        self.assertEqual(P._fmt_size(None), "?")
        self.assertEqual(P._fmt_size(-1), "?")
        self.assertEqual(P._fmt_size(0), "0 B")
        self.assertEqual(P._fmt_size(1023), "1023 B")
        self.assertEqual(P._fmt_size(1024), "1.0 KB")
        self.assertEqual(P._fmt_size(1536), "1.5 KB")
        self.assertEqual(P._fmt_size(1024 * 1024), "1.0 MB")
        self.assertEqual(P._fmt_size(1024 ** 3), "1.00 GB")

    def test_fmt_rate(self):
        self.assertEqual(self._cls()._fmt_rate(1536.9), "1.5 KB/s")

    def test_fmt_eta_rounds_to_nearest_second(self):
        P = self._cls()
        self.assertEqual(P._fmt_eta(0), "0:00")
        self.assertEqual(P._fmt_eta(3.4), "0:03")
        self.assertEqual(P._fmt_eta(59.6), "1:00")
        self.assertEqual(P._fmt_eta(125), "2:05")


class TestDisconnectHeuristic(_Base):
    def test_disconnect_messages(self):
        p = self._panel()
        for msg in ("Socket is closed",
                    "Connection reset by peer",
                    "[Errno 32] Broken pipe",
                    "EOF during negotiation",
                    "Server connection dropped: ",
                    "SSH session not active / channel closed"):
            self.assertTrue(p._looks_like_disconnect(msg), msg)

    def test_non_disconnect_messages(self):
        p = self._panel()
        for msg in ("", "Permission denied",
                    "No such file or directory: /a/b"):
            self.assertFalse(p._looks_like_disconnect(msg), repr(msg))


class TestEntriesSortFilter(_Base):
    def _entries(self):
        return [
            _make_entry("zeta.txt", size=10, mtime=3.0),
            _make_entry("Alpha.md", size=30, mtime=1.0),
            _make_entry("beta", is_dir=True, mtime=2.0),
            _make_entry("Sub", is_dir=True, mtime=5.0),
        ]

    def test_dirs_always_first(self):
        p = self._panel()
        for key in ("name", "size", "modified", "type"):
            for desc in (False, True):
                p._sort_key, p._sort_desc = key, desc
                out = p._sorted_entries(self._entries())
                self.assertEqual([e.is_dir for e in out],
                                 [True, True, False, False],
                                 f"key={key} desc={desc}")

    def test_name_sort_case_insensitive(self):
        p = self._panel()
        p._sort_key, p._sort_desc = "name", False
        out = p._sorted_entries(self._entries())
        self.assertEqual([e.name for e in out],
                         ["beta", "Sub", "Alpha.md", "zeta.txt"])
        p._sort_desc = True
        out = p._sorted_entries(self._entries())
        self.assertEqual([e.name for e in out],
                         ["Sub", "beta", "zeta.txt", "Alpha.md"])

    def test_size_sort_desc(self):
        p = self._panel()
        p._sort_key, p._sort_desc = "size", True
        out = p._sorted_entries(self._entries())
        self.assertEqual([e.name for e in out if not e.is_dir],
                         ["Alpha.md", "zeta.txt"])

    def test_type_sort_by_extension(self):
        p = self._panel()
        p._sort_key, p._sort_desc = "type", False
        out = p._sorted_entries(
            [_make_entry("b.txt"), _make_entry("a.zip"), _make_entry("c.md")])
        self.assertEqual([e.name for e in out], ["c.md", "b.txt", "a.zip"])

    def test_visible_entries_hides_dotfiles(self):
        p = self._panel()
        entries = [_make_entry(".git", is_dir=True),
                   _make_entry(".env"), _make_entry("app.py")]
        p._show_hidden = False
        self.assertEqual([e.name for e in p._visible_entries(entries)],
                         ["app.py"])
        p._show_hidden = True
        self.assertEqual(len(p._visible_entries(entries)), 3)


class TestEntriesFingerprint(_Base):
    def test_ignores_order_size_mtime(self):
        from remote_explorer_widget import RemoteExplorerPanel as P
        a = [_make_entry("a", size=1, mtime=1.0), _make_entry("d", is_dir=True)]
        b = [_make_entry("d", is_dir=True), _make_entry("a", size=99, mtime=9.0)]
        self.assertEqual(P._entries_fingerprint(a), P._entries_fingerprint(b))

    def test_detects_rename_and_type_change(self):
        from remote_explorer_widget import RemoteExplorerPanel as P
        base = [_make_entry("a")]
        self.assertNotEqual(P._entries_fingerprint(base),
                            P._entries_fingerprint([_make_entry("b")]))
        self.assertNotEqual(P._entries_fingerprint(base),
                            P._entries_fingerprint([_make_entry("a", is_dir=True)]))


class TestRemoteTreePoll(_Base):
    def test_metadata_refresh_preserves_text_being_renamed(self):
        from PyQt6.QtWidgets import QLineEdit
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        panel = self._panel()
        panel._stack.setCurrentWidget(panel._tree_page)
        panel.show()
        panel._sort_key, panel._sort_desc = 'size', False
        panel._current_path = '/x'
        panel._apply_top_level([_make_entry('a.md', size=1), _make_entry('b.md', size=2)])
        item = panel._tree.topLevelItem(0)
        panel._tree.setCurrentItem(item)
        panel._tree.editItem(item)
        self.app.processEvents()
        editor = panel._tree.findChild(QLineEdit)
        QTest.keyClicks(editor, 'draft')
        panel._auto_refresh_apply('/x', [_make_entry('a.md', size=3), _make_entry('b.md', size=2)])
        self.app.processEvents()
        self.assertEqual(editor.text(), 'draft.md')
        with mock.patch.object(panel, '_do_inline_rename') as rename:
            QTest.keyClick(editor, Qt.Key.Key_Return)
            self.app.processEvents()
            self.assertEqual(rename.call_args.args, (_make_entry('a.md', size=3), item, 'draft.md'))

    def test_tick_waits_for_root_and_expanded_directory_listings(self):
        from ssh_session import RemoteEntry
        panel = self._panel()
        panel.show()
        session = panel._session = mock.Mock()
        root, children = Future(), Future()
        session.submit.side_effect = [root, children]
        panel._current_path = '/x'
        panel._populate_tree_root()
        with mock.patch.object(panel, '_submit_auto_refresh') as poll:
            panel._auto_refresh_tick()
            poll.assert_not_called()
            root.set_result([_make_entry('shelf', True)])
            panel._tree.topLevelItem(0).setExpanded(True)
            self.assertEqual(panel._collect_auto_refresh_paths(), ['/x'])
            children.set_result([RemoteEntry('page.md', '/x/shelf/page.md', False)])
            self.assertEqual(panel._collect_auto_refresh_paths(), ['/x', '/x/shelf'])
            panel._auto_refresh_tick()
            self.assertEqual(poll.call_args_list, [mock.call(session, '/x'), mock.call(session, '/x/shelf')])

    def test_poll_recovers_failed_navigation_without_reusing_old_children(self):
        from remote_explorer_widget import _ROLE_LOADED
        from ssh_session import RemoteEntry

        panel = self._panel()
        panel.show()
        panel._current_path = '/old'
        panel._apply_top_level([RemoteEntry('books', '/old/books', True)])
        old = panel._tree.topLevelItem(0)
        old.setData(0, _ROLE_LOADED, True)
        panel._apply_children(old, 0, [RemoteEntry('old.md', '/old/books/old.md', False)])
        old.setExpanded(True)

        session = panel._session = mock.Mock()
        listing, retry = Future(), Future()
        session.submit.side_effect = [listing, retry]
        panel._current_path = '/new'
        panel._populate_tree_root()
        with mock.patch.object(panel, '_toast_error'):
            listing.set_exception(OSError('temporarily unavailable'))
        self.assertEqual(panel._collect_auto_refresh_paths(), ['/new'])
        panel._auto_refresh_tick()
        retry.set_result([RemoteEntry('books', '/new/books', True)])
        self.app.processEvents()
        self.assertIsNone(panel._find_item_by_path('/old/books/old.md'))
        self.assertFalse(panel._find_item_by_path('/new/books').data(0, _ROLE_LOADED))

    def test_changed_sort_values_reorder_existing_rows_without_losing_focus(self):
        from remote_explorer_widget import _ROLE_ENTRY
        for key in ('size', 'modified'):
            for reverse in (False, True):
                with self.subTest(key=key, descending=reverse):
                    panel = self._panel()
                    panel._current_path = '/x'
                    panel._sort_key, panel._sort_desc = key, reverse
                    panel._apply_top_level([_make_entry('folder', True), _make_entry('a', size=1, mtime=1),
                                            _make_entry('b', size=2, mtime=2)])
                    folder = panel._find_item_by_path('/x/folder')
                    folder.setExpanded(True)
                    current = panel._find_item_by_path('/x/a')
                    panel._tree.setCurrentItem(current)
                    updated = [_make_entry('a', size=3, mtime=3), _make_entry('b', size=2, mtime=2),
                               _make_entry('folder', True)]
                    session = panel._session = mock.Mock()
                    future = session.submit.return_value = Future()
                    panel._submit_auto_refresh(session, '/x')
                    future.set_result(updated)
                    self.app.processEvents()
                    names = [panel._tree.topLevelItem(i).text(0) for i in range(3)]
                    self.assertEqual(names, [entry.name for entry in panel._sorted_entries(updated)])
                    self.assertIs(panel._tree.currentItem(), current)
                    self.assertTrue(current.isSelected())
                    self.assertTrue(folder.isExpanded())
                    self.assertEqual(current.data(0, _ROLE_ENTRY), updated[0])

    def test_type_changes_and_insertions_update_nested_rows_in_order(self):
        from remote_explorer_widget import _ROLE_ENTRY, _ROLE_LOADED
        from ssh_session import RemoteEntry

        panel = self._panel()
        panel._current_path = '/x'
        panel._apply_top_level([_make_entry('shelf', True)])
        shelf = panel._tree.topLevelItem(0)
        shelf.setData(0, _ROLE_LOADED, True)
        shelf.setExpanded(True)

        def child(name, directory=False):
            return RemoteEntry(name, '/x/shelf/' + name, directory)

        previous = [child('guide.md'), child('notes.json')]
        panel._apply_children(shelf, 0, previous)
        kept = shelf.child(0)
        panel._tree.setCurrentItem(kept)
        for directory in (True, False):
            entries = [child('notes.json', directory), child('appendix.py'), previous[0]]
            panel._auto_refresh_apply('/x/shelf', entries)
            rows = [shelf.child(i) for i in range(shelf.childCount())]
            self.assertEqual([item.text(0) for item in rows],
                             [entry.name for entry in panel._sorted_entries(entries)])
            changed = panel._find_item_by_path('/x/shelf/notes.json')
            self.assertEqual(changed.data(0, _ROLE_ENTRY).is_dir, directory)
            self.assertEqual(changed.childCount(), int(directory))
            self.assertIs(panel._tree.currentItem(), kept)
            self.assertTrue(shelf.isExpanded())

    def test_late_subdirectory_poll_cannot_undo_manual_refresh(self):
        from remote_explorer_widget import _ROLE_LOADED
        from ssh_session import RemoteEntry

        for manual_first in (True, False):
            with self.subTest(manual_first=manual_first):
                panel = self._panel()
                panel._current_path = '/x'
                panel._apply_top_level([_make_entry('shelf', True)])
                parent = panel._tree.topLevelItem(0)
                parent.setData(0, _ROLE_LOADED, True)
                session = panel._session = mock.Mock()
                poll, manual = Future(), Future()
                session.submit.side_effect = [poll, manual]
                panel._auto_refresh_pending = 1
                panel._submit_auto_refresh(session, '/x/shelf')
                panel._reload_subtree(parent, '/x/shelf')
                responses = [(manual, 'current.md'), (poll, 'stale.py')]
                for future, name in responses if manual_first else reversed(responses):
                    future.set_result([RemoteEntry(name, '/x/shelf/' + name, False)])
                self.app.processEvents()
                self.assertEqual(parent.child(0).text(0), 'current.md')
                self.assertEqual(panel._auto_refresh_pending, 0)

    def test_late_poll_cannot_replace_another_host_or_a_newer_root_listing(self):
        for switch_host in (True, False):
            with self.subTest(switch_host=switch_host):
                panel = self._panel()
                panel._current_path = '/x'
                previous = panel._session = mock.Mock()
                pending = previous.submit.return_value = Future()
                panel._submit_auto_refresh(previous, '/x')
                if switch_host:
                    panel._session = mock.Mock()
                else:
                    panel._top_level_gen += 1
                panel._apply_top_level([_make_entry('current.md')])
                panel._auto_refresh_pending = 1
                pending.set_result([_make_entry('obsolete.py')])
                self.app.processEvents()
                self.assertEqual(panel._tree.topLevelItem(0).text(0), 'current.md')
                self.assertEqual(panel._auto_refresh_pending, 1)


class TestCreateFromContextMenu(_Base):
    def test_default_app_opens_only_successful_downloads_in_isolated_paths(self):
        from PyQt6.QtGui import QDesktopServices
        from PyQt6.QtWidgets import QMenu
        from message_box import MessageBox as QMessageBox
        from i18n import t

        panel = self._panel()
        panel._session = mock.Mock()
        panel._session.host_config.alias = "test-host"
        futures = [Future() for _ in range(3)]
        panel._session.submit.side_effect = futures
        entry = _make_entry("测试 #1.txt")

        def select(menu, *_):
            next(action for action in menu.actions()
                 if action.text() == t("remote.open_temp_copy")).trigger()

        with mock.patch.object(QMenu, "exec", select), mock.patch.object(
                QDesktopServices, "openUrl", side_effect=[True, False]) as launch, mock.patch.object(
                QMessageBox, "warning") as warning:
            for search in (False, True, True):
                item = None if search else panel._make_item(entry)
                panel._show_file_context_menu(entry, item, search=search)
            paths = [Path(call.args[2]) for call in panel._session.submit.call_args_list]
            self.assertEqual(len(set(paths)), 3)
            self.assertTrue(all(path.name == entry.name for path in paths))
            launch.assert_not_called()
            futures[2].set_exception(EOFError())
            self.assertIn("EOFError", warning.call_args.args[-1])
            launch.assert_not_called()
            for index in (1, 0):
                paths[index].write_text(str(index))
                futures[index].set_result(None)
            self.assertEqual([Path(call.args[0].toLocalFile()) for call in launch.call_args_list],
                             [paths[1], paths[0]])
            self.assertEqual(warning.call_count, 2)

    def test_stale_download_signals_after_switch_close_and_retry(self):
        from PyQt6.QtGui import QDesktopServices
        from threading import Thread

        panel = self._panel()
        first = mock.Mock()
        first.host_config.alias = "first"
        second = mock.Mock()
        second.host_config.alias = "second"
        entry = _make_entry("big.bin", size=5 * 1024**3)
        with mock.patch.object(QDesktopServices, "openUrl", return_value=True) as launch, mock.patch.object(
                panel, "_toast_error") as error:
            for stale_session in (second, None):
                panel._session = first
                future = Future()
                first.submit.return_value = future
                panel._download_to_local(entry, open_after=True)
                progress = first.submit.call_args.args[-1]
                def finish():
                    progress(3 * 1024**3, entry.size)
                    if stale_session is None:
                        future.set_exception(ConnectionError("closed"))
                    else:
                        future.set_result(None)

                worker = Thread(target=finish)
                worker.start()
                worker.join()
                if stale_session is None:
                    panel.close()
                else:
                    panel._session = stale_session
                panel._subtitle_label.setText("current")
                self.app.processEvents()
                self.assertEqual(panel._subtitle_label.text(), "current")
                launch.assert_not_called()
                error.assert_not_called()
            panel._session = second
            second.submit.return_value = Future()
            panel._download_to_local(entry, open_after=True)
            progress = second.submit.call_args.args[-1]
            progress(entry.size, entry.size)
            self.assertIn(panel._fmt_size(entry.size), panel._subtitle_label.text())
            second.submit.return_value.set_result(None)
            launch.assert_called_once()

    def test_default_app_handles_session_shutdown_before_submit(self):
        from PyQt6.QtGui import QDesktopServices
        panel = self._panel()
        panel._session = mock.Mock()
        panel._session.host_config.alias = "closed-host"
        panel._session.submit.side_effect = RuntimeError("session closed")
        with mock.patch.object(panel, "_toast_error") as error, mock.patch.object(
                QDesktopServices, "openUrl") as launch:
            panel._download_to_local(_make_entry("file.txt"), open_after=True)
            error.assert_called_once_with("session closed")
            launch.assert_not_called()
            self.assertEqual(panel._subtitle_label.text(), "closed-host")

    def test_folder_shortcut_on_nested_file_targets_its_remote_parent(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QAction
        from PyQt6.QtTest import QTest
        from ssh_session import RemoteEntry

        panel = self._panel()
        tree = panel._tree
        parent = panel._make_item(_make_entry("photos", is_dir=True))
        tree.addTopLevelItem(parent)
        child = panel._make_item(RemoteEntry(name="sky.png", path="/x/photos/sky.png", is_dir=False))
        parent.addChild(child)
        parent.setExpanded(True)
        panel._stack.setCurrentWidget(panel._tree_page)
        panel.show()
        panel.activateWindow()
        self.app.processEvents()
        action = QAction(panel)
        action.setShortcut("Ctrl+Shift+N")
        panel.addAction(action)
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=tree.visualItemRect(child).center())
        with mock.patch.object(panel, "_new_folder_at") as create:
            QTest.keyClick(tree, Qt.Key.Key_N,
                           Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
            create.assert_called_once_with("/x/photos", parent)

    def test_creation_actions_use_clicked_directory_or_file_parent(self):
        from PyQt6.QtCore import QPoint
        from PyQt6.QtWidgets import QMenu
        from i18n import t
        from ssh_session import RemoteEntry

        for location in ("blank", "root_file", "nested_file", "directory"):
            for kind in (("file", "folder", "sibling") if location == "directory" else ("file", "folder")):
                with self.subTest(location=location, kind=kind):
                    p = self._panel()
                    p._session = mock.Mock()
                    p._current_path = "/work"
                    parent = p._make_item(RemoteEntry(
                        name="sub", path="/work/sub", is_dir=True))
                    p._tree.addTopLevelItem(parent)
                    child = p._make_item(RemoteEntry(
                        name="test.py", path="/work/sub/test.py", is_dir=False))
                    parent.addChild(child)
                    root_file = p._make_item(RemoteEntry(
                        name="test.py", path="/work/test.py", is_dir=False))
                    p._tree.addTopLevelItem(root_file)
                    item, target, target_item = {
                        "blank": (None, "/work", None),
                        "root_file": (root_file, "/work", None),
                        "nested_file": (child, "/work/sub", parent),
                        "directory": (parent, "/work/sub", parent),
                    }[location]
                    method = "_new_file_at" if kind == "file" else "_new_folder_at"
                    label = t("remote.new_file" if kind == "file" else "remote.new_folder")

                    if kind == "sibling":
                        label = t("explorer.new_sibling_folder")
                        target, target_item = "/work", None

                    def trigger(menu, *_args):
                        actions = [a for a in menu.actions() if a.text() == label]
                        self.assertEqual(len(actions), 1)
                        actions[0].trigger()

                    with mock.patch.object(p._tree, "itemAt", return_value=item), \
                            mock.patch.object(QMenu, "exec", trigger), \
                            mock.patch.object(p, method) as create:
                        p._on_context_menu(QPoint())
                    create.assert_called_once_with(target, target_item)

    def test_new_file_edits_server_selected_name_and_refreshes_its_parent(self):
        p = self._panel()
        parent = p._make_item(_make_entry("sub", is_dir=True))
        p._tree.addTopLevelItem(parent)
        parent.addChild(p._make_item(_make_entry("untitled")))
        parent.addChild(p._make_item(_make_entry("untitled2")))
        p._session = mock.Mock()
        fut = Future()
        p._session.submit.return_value = fut
        with mock.patch.object(p, "_reload_subtree") as refresh:
            p._new_file_at("/x/sub", parent)
            p._session.submit.assert_called_once_with(
                p._session.create_unique, "/x/sub", "untitled", False)
            self.assertIsNone(p._pending_edit)
            fut.set_result("/x/sub/untitled4")
            refresh.assert_called_once_with(parent, "/x/sub")
        self.assertEqual(p._pending_edit, (p._current_path, "/x/sub/untitled4", False))

    def test_switch_focus_before_remote_creation_returns(self):
        p = self._panel()
        p._stack.setCurrentWidget(p._tree_page)
        p.show()
        p.activateWindow()
        self.app.setActiveWindow(p)
        p._tree.setFocus()
        self.app.processEvents()
        self.assertTrue(p._tree.hasFocus())
        p._session = mock.Mock()
        future = Future()
        p._session.submit.return_value = future
        with mock.patch.object(p, "_refresh_current_view") as refresh:
            p._new_folder_at("/x", None)
            p._search_edit.setFocus()
            future.set_result("/x/album")
            refresh.assert_called_once()
        self.assertIsNone(p._pending_edit)
        self.assertTrue(p._search_edit.hasFocus())

    def test_switch_before_queued_file_changes_reach_ui(self):
        from threading import Thread
        p = self._panel()
        p._session = mock.Mock()
        create, rename = Future(), Future()
        p._session.submit.side_effect = [create, rename]
        with mock.patch.object(p, "_refresh_current_view") as refresh, \
                mock.patch.object(p, "_toast_error") as toast:
            p._new_folder_at("/x", None)
            p._do_inline_rename(_make_entry("old"), None, "new")
            def finish():
                create.set_result(None)
                rename.set_exception(OSError("socket is closed"))
            worker = Thread(target=finish)
            worker.start()
            worker.join()
            p._session = mock.Mock()
            self.app.processEvents()
            refresh.assert_not_called()
            toast.assert_not_called()
            self.assertIsNone(p._pending_edit)

    def test_create_completion_after_navigation_does_not_start_an_edit(self):
        p = self._panel()
        p._current_path = "/x"
        p._session = mock.Mock()
        future = Future()
        p._session.submit.return_value = future
        p._new_file_at("/x", None)
        p._current_path = "/elsewhere"
        with mock.patch.object(p, "_refresh_current_view") as refresh:
            future.set_result("/x/untitled")
            self.assertIsNone(p._pending_edit)
            refresh.assert_not_called()

    def test_create_refresh_finds_rebuilt_parent(self):
        p = self._panel()
        p._session = mock.Mock()
        p._current_path = "/x"
        p._apply_top_level([_make_entry("sub", is_dir=True)])
        parent = p._tree.topLevelItem(0)
        future = Future()
        p._session.submit.return_value = future
        p._new_file_at("/x/sub", parent)
        p._apply_top_level([_make_entry("sub", is_dir=True)])
        with mock.patch.object(p, "_reload_subtree") as refresh:
            future.set_result("/x/sub/untitled")
            refresh.assert_called_once_with(p._tree.topLevelItem(0), "/x/sub")

    def test_batch_delete_refreshes_once_per_parent_and_reports_failures_together(self):
        from message_box import MessageBox as QMessageBox
        p = self._panel()
        p._session = mock.Mock()
        entries = []
        parents = []
        for name in ("one", "two"):
            parent = p._make_item(_make_entry(name, is_dir=True))
            p._tree.addTopLevelItem(parent)
            parents.append(parent)
            for child in ("a", "b", "c"):
                entry = _make_entry(name + "/" + child)
                item = p._make_item(entry)
                parent.addChild(item)
                entries.append((entry, item))
        futures = [Future() for _ in entries]
        p._session.submit.side_effect = futures
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                mock.patch.object(p, "_reload_subtree") as refresh, \
                mock.patch.object(p, "_toast_error") as toast:
            p._delete_entries(entries)
            for i, future in enumerate(futures):
                if i == len(futures) - 1:
                    refresh.assert_not_called()
                    toast.assert_not_called()
                if i in (2, 4):
                    future.set_exception(PermissionError("denied"))
                else:
                    future.set_result(None)
            self.assertEqual(refresh.call_args_list,
                             [mock.call(parents[0], "/x/one"), mock.call(parents[1], "/x/two")])
            toast.assert_called_once_with("/x/one/c: denied\n/x/two/b: denied")

    def test_created_item_is_selected_for_inline_rename_after_refresh(self):
        p = self._panel()
        p._pending_edit = (p._current_path, "/x/untitled", False)
        with mock.patch.object(p._tree, "editItem") as edit:
            p._apply_top_level([_make_entry("untitled")])
            self.app.processEvents()
        item = p._tree.topLevelItem(0)
        edit.assert_called_once_with(item, 0)
        self.assertIs(p._tree.currentItem(), item)
        self.assertIsNone(p._pending_edit)


class TestTempLocalPath(_Base):
    def test_alias_sanitized_and_remote_dirs_mirrored(self):
        import remote_explorer_widget as rew
        path = rew._editor_cache_path(
            "my host:1", "/var/log/app.log", "app.log")
        # 根目录是进程级私有 mkdtemp（不再是可预测的 smart_terminal_remote_<alias>）
        expected_tail = os.path.join("my_host_1", "var", "log", "app.log")
        self.assertTrue(path.endswith(expected_tail), path)
        self.assertTrue(path.startswith(rew._remote_cache_root() + os.sep), path)
        self.assertTrue(os.path.isdir(os.path.dirname(path)))


class _FakeSession:
    """submit 即刻完成的假 SSH 会话：只记录提交了什么，不做任何 IO。

    has_tar 默认 False → 走逐文件兜底路径；置 True 可验证 tar 批量快路径。
    """

    def __init__(self, has_tar=False):
        self.calls = []          # (fn_name, args)
        self.has_tar = has_tar

    def submit(self, fn, *args):
        self.calls.append((fn.__name__, args))
        fut = Future()
        # 探测类调用要真实返回结果，其余只记录不执行
        if fn.__name__ in ("remote_has_tar", "upload_files_tar", "upload_directory", "listdir", "reserve", "publish"):
            fut.set_result(fn(*args))
        else:
            fut.set_result(None)
        return fut

    def remote_has_tar(self):
        return self.has_tar

    def listdir(self, path, use_cache=True):
        return []

    def create_unique(self, parent, base, directory, *, mode=None):
        return f'{parent}/{base}'

    def rename(self, old, new):
        self.calls.append(('rename', (old, new)))

    def remove_tree(self, path):
        self.calls.append(('remove_tree', (path,)))

    def upload_files_tar(self, items, remote_dir, total_bytes=0,
                         progress_cb=None, should_stop=None):
        return []

    def mkdir(self, path):
        self.calls.append(('mkdir', (path,)))

    def upload_with_progress(self, local_path, remote_path, cb):
        self.calls.append(('upload_with_progress', (local_path, remote_path, cb)))

    def upload_dir_tar(self, local_dir, remote_dir, total_bytes=0,
                       progress_cb=None):
        pass

    def abort(self):
        pass


class TestUploadPathMapping(_Base):
    def test_local_tree_maps_to_posix_remote_paths(self):
        p = self._panel()
        src = Path(tempfile.mkdtemp())
        (src / "a.txt").write_text("aa", encoding="utf-8")
        (src / "sub").mkdir()
        (src / "sub" / "b.txt").write_text("b", encoding="utf-8")

        sess = _FakeSession()
        p._upload_local_dir(sess, str(src), "/dst/dir")

        mkdirs = [a[0] for n, a in sess.calls if n == "mkdir"]
        uploads = {os.path.basename(a[0]): a[1]
                   for n, a in sess.calls if n == "upload_with_progress"}
        self.assertIn("/dst/dir", mkdirs)          # 先建目标目录
        self.assertIn("/dst/dir/sub", mkdirs)      # 子目录用 posix 分隔符
        self.assertEqual(uploads["a.txt"], "/dst/dir/a.txt")
        self.assertEqual(uploads["b.txt"], "/dst/dir/sub/b.txt")

    def test_tar_fast_path_used_when_remote_has_tar(self):
        """远端有 tar → 整目录走 upload_dir_tar 单流上传，不逐文件 SFTP。"""
        p = self._panel()
        src = Path(tempfile.mkdtemp())
        (src / "a.txt").write_text("aa", encoding="utf-8")
        (src / "sub").mkdir()
        (src / "sub" / "b.txt").write_text("bbb", encoding="utf-8")

        sess = _FakeSession()

        def remote_has_tar():
            return True
        sess.remote_has_tar = remote_has_tar
        p._upload_local_dir(sess, str(src), "/dst/dir")

        names = [n for n, _ in sess.calls]
        self.assertIn("upload_dir_tar", names)
        self.assertNotIn("upload_with_progress", names)
        self.assertNotIn("mkdir", names)  # mkdir -p 由远端命令完成
        tar_call = next(a for n, a in sess.calls if n == "upload_dir_tar")
        self.assertEqual(tar_call[0], str(src))
        self.assertEqual(tar_call[1], "/dst/dir")
        self.assertEqual(tar_call[2], 2 + 3)  # total_bytes = 文件字节和

    def test_cancel_while_preparing_a_directory_keeps_qt_responsive(self):
        from threading import Event, get_ident
        from PyQt6.QtCore import QTimer
        from unittest.mock import patch
        import remote_explorer_widget as remote

        panel = self._panel()
        session = _FakeSession(has_tar=True)
        panel._session = session
        panel._refresh_upload_target = lambda *_: None
        local = Path(tempfile.mkdtemp())
        entered, finished, release = Event(), Event(), Event()
        workers = []
        ui_thread = get_ident()

        def scan(path, **options):
            workers.append(get_ident())
            entered.set()
            try:
                assert release.wait(5)
                return 0, []
            finally:
                finished.set()

        def cancel_when_scanning():
            if entered.is_set():
                panel._active_transfer_job()._button.click()
                timer.stop()

        timer = QTimer()
        timer.timeout.connect(cancel_when_scanning)
        timer.start(10)
        try:
            with patch.object(remote, '_scan_upload_tree', side_effect=scan):
                panel._upload_paths([str(local)], '/destination', None)
            self.assertTrue(entered.is_set())
            self.assertFalse(finished.is_set())
            self.assertTrue(all(thread != ui_thread for thread in workers))
            self.assertFalse(any(name == 'upload_files_tar' for name, _ in session.calls))
        finally:
            timer.stop()
            release.set()
            if entered.is_set():
                self.assertTrue(finished.wait(2))


class TestProgressBarBytes(_Base):
    """进度条按字节推进的回归测试。

    历史 bug：进度条刻度是「已完成的 future 数」，单任务传输（整目录 tar
    流、单个大文件）永远是 0/1 —— 文字里字节数在涨，条子却全程空着，
    传完瞬间才跳满。
    """

    def _run_with_live_bytes(self, panel, sizes):
        """跑一次 _wait_future_with_progress，中途采样进度条的值。"""
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QProgressDialog

        fut = Future()
        live = {"bytes": 0}
        sampled = {}

        def feed():
            live["bytes"] = 50           # 100 字节总量的一半

        def sample_and_finish():
            dlgs = panel.findChildren(QProgressDialog)
            if dlgs:
                sampled["value"] = dlgs[0].value()
                sampled["max"] = dlgs[0].maximum()
            fut.set_result(None)

        QTimer.singleShot(60, feed)
        QTimer.singleShot(260, sample_and_finish)   # 中间至少跑过一次 tick
        panel._wait_future_with_progress([fut], "x", sizes=sizes, live=live)
        return sampled

    def test_finished_transfers_release_their_progress_dialogs(self):
        from PyQt6.QtCore import QEvent
        from PyQt6.QtWidgets import QProgressDialog
        panel = self._panel()
        for failed in (False, True):
            fut = Future()
            if failed:
                fut.set_exception(OSError("transfer failed"))
                with self.assertRaisesRegex(RuntimeError, "transfer failed"):
                    panel._wait_future_with_progress([fut], "copy")
            else:
                fut.set_result(None)
                panel._wait_future_with_progress([fut], "copy")
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.assertEqual(panel.findChildren(QProgressDialog), [])

    def test_bar_advances_with_bytes_on_single_transfer(self):
        p = self._panel()
        sampled = self._run_with_live_bytes(p, sizes=[100])
        self.assertTrue(sampled, "未采样到进度对话框")
        # 传了一半 → 进度条应在中点附近，而不是停在 0
        self.assertGreater(sampled["max"], 1,
                           "总字节已知时刻度不应是「任务数」")
        ratio = sampled["value"] / sampled["max"]
        self.assertAlmostEqual(ratio, 0.5, delta=0.05,
                               msg=f"进度条未随字节推进: {sampled}")

    def test_bar_falls_back_to_task_count_without_sizes(self):
        """总字节未知（无 sizes）时退化为按任务数计数，不应崩。"""
        p = self._panel()
        sampled = self._run_with_live_bytes(p, sizes=None)
        self.assertEqual(sampled.get("max"), 1)
        self.assertEqual(sampled.get("value"), 0)   # 唯一任务尚未完成


class TestUploadDirTarStream(_Base):
    """SSHSession.upload_dir_tar 的流正确性（假 channel，不碰网络）。"""

    def test_streams_valid_tar_and_quotes_command(self):
        import io
        import tarfile as tarfile_mod
        from ssh_session import SSHSession, HostConfig

        buf = bytearray()

        class _FakeChan:
            cmd = None
            write_closed = False

            def settimeout(self, t):
                pass

            def exec_command(self, cmd):
                self.cmd = cmd

            def sendall(self, data):
                buf.extend(data)

            def recv_stderr_ready(self):
                return False

            def recv_ready(self):
                return False

            def shutdown_write(self):
                self.write_closed = True

            def exit_status_ready(self):
                return True

            def recv_exit_status(self):
                return 0

            def close(self):
                pass

        chan = _FakeChan()

        class _FakeTransport:
            def open_session(self, timeout=None):
                return chan

            def is_active(self):
                return True

        class _FakeClient:
            def get_transport(self):
                return _FakeTransport()

        sess = SSHSession(HostConfig(alias="t", hostname="h"))
        try:
            sess._client = _FakeClient()

            src = Path(tempfile.mkdtemp())
            (src / "a.txt").write_text("hello", encoding="utf-8")
            (src / "sub").mkdir()
            (src / "sub" / "b.txt").write_text("world!", encoding="utf-8")

            progress = []
            sess.upload_dir_tar(str(src), "/dst/my dir", total_bytes=11,
                                progress_cb=lambda d, t: progress.append((d, t)))

            # 远端命令：mkdir -p + tar -x，目标路径经 shell 引号保护
            self.assertIn("mkdir -p '/dst/my dir'", chan.cmd)
            self.assertRegex(chan.cmd, r"tar -xz?pf - -C '/dst/my dir'")
            self.assertTrue(chan.write_closed)

            # 灌出去的字节必须是合法 tar 且内容一致（流可能是压缩的）
            gz = bytes(buf[:2]) == b"\x1f\x8b"
            tf = tarfile_mod.open(fileobj=io.BytesIO(bytes(buf)),
                                  mode="r:gz" if gz else "r:")
            names = {m.name for m in tf.getmembers()}
            self.assertIn("./a.txt", names)
            self.assertIn("./sub/b.txt", names)
            self.assertEqual(tf.extractfile("./a.txt").read(), b"hello")
            self.assertEqual(tf.extractfile("./sub/b.txt").read(), b"world!")

            # 进度回调发生过，且 bytes_done 被 total 封顶
            self.assertTrue(progress)
            self.assertLessEqual(max(d for d, _ in progress), 11)
        finally:
            sess._executor.shutdown(wait=False)


class _TarStreamHarness:
    """收集 SSHSession 往通道里灌的 tar 字节（假 channel，不碰网络）。"""

    def __init__(self):
        self.buf = bytearray()
        harness = self

        class _FakeChan:
            cmd = None
            write_closed = False

            def settimeout(self, t):
                pass

            def exec_command(self, cmd):
                self.cmd = cmd

            def sendall(self, data):
                harness.buf.extend(data)

            def recv_stderr_ready(self):
                return False

            def recv_ready(self):
                return False

            def shutdown_write(self):
                self.write_closed = True

            def exit_status_ready(self):
                return True

            def recv_exit_status(self):
                return 0

            def close(self):
                pass

        self.chan = _FakeChan()

        class _FakeTransport:
            def open_session(self_inner, timeout=None):
                return harness.chan

            def is_active(self_inner):
                return True

        class _FakeClient:
            def get_transport(self_inner):
                return _FakeTransport()

        self.client = _FakeClient()

    def is_gzip(self):
        return bytes(self.buf[:2]) == b"\x1f\x8b"

    def members(self):
        import io
        import tarfile as tarfile_mod
        # 流可能是压缩的（文本批次默认压缩上传），按 magic 自动判断
        mode = "r:gz" if self.is_gzip() else "r:"
        tf = tarfile_mod.open(fileobj=io.BytesIO(bytes(self.buf)), mode=mode)
        return {m.name: tf for m in tf.getmembers()}, tf


class TestUploadFilesTar(_Base):
    """多文件批量上传：一条 tar 流，而不是 N 次逐文件往返。"""

    def _session(self, harness):
        from ssh_session import SSHSession, HostConfig
        sess = SSHSession(HostConfig(alias="t", hostname="h"))
        sess._client = harness.client
        return sess

    def test_batch_lands_as_one_tar_with_basenames(self):
        harness = _TarStreamHarness()
        sess = self._session(harness)
        try:
            src = Path(tempfile.mkdtemp())
            (src / "a.txt").write_text("hello", encoding="utf-8")
            (src / "b b.txt").write_text("spaces", encoding="utf-8")
            (src / "dir").mkdir()
            (src / "dir" / "c.txt").write_text("nested", encoding="utf-8")

            progress = []
            skipped = sess.upload_files_tar(
                [str(src / "a.txt"), str(src / "b b.txt"), str(src / "dir")],
                "/dst/my target", total_bytes=17,
                progress_cb=lambda d, t: progress.append((d, t)))

            self.assertEqual(skipped, [])
            # 目标路径经 shell 引号保护（带空格也不会被拆开）
            self.assertRegex(harness.chan.cmd,
                             r"tar -xz?pf - -C '/dst/my target'")
            names, tf = harness.members()
            # 归档里用 basename：拖进来的东西直接落在目标目录下
            self.assertIn("a.txt", names)
            self.assertIn("b b.txt", names)
            self.assertIn("dir/c.txt", names)
            self.assertEqual(tf.extractfile("a.txt").read(), b"hello")
            self.assertEqual(tf.extractfile("dir/c.txt").read(), b"nested")
            self.assertTrue(progress)
            self.assertLessEqual(max(d for d, _ in progress), 17)
        finally:
            sess._executor.shutdown(wait=False)

    def test_unreadable_entry_is_skipped_not_fatal(self):
        """一个读不了的文件不该让另外 299 个也传不上去。"""
        harness = _TarStreamHarness()
        sess = self._session(harness)
        try:
            src = Path(tempfile.mkdtemp())
            (src / "ok.txt").write_text("fine", encoding="utf-8")
            missing = str(src / "gone.txt")

            skipped = sess.upload_files_tar([str(src / "ok.txt"), missing],
                                            "/dst", total_bytes=4)
            self.assertEqual([p for p, _why in skipped], [missing])
            names, tf = harness.members()
            self.assertIn("ok.txt", names)
        finally:
            sess._executor.shutdown(wait=False)


class TestTarCompression(_Base):
    """慢链路上最大的一块：文本批次压着传，字节数直接砍掉几倍。"""

    def _session(self, harness, has_gzip=True):
        from ssh_session import SSHSession, HostConfig
        sess = SSHSession(HostConfig(alias="t", hostname="h"))
        sess._client = harness.client
        sess._remote_has_gzip = has_gzip
        return sess

    def _batch(self, sess, harness, names, payload=b"x" * 4096):
        src = Path(tempfile.mkdtemp())
        paths = []
        for n in names:
            f = src / n
            f.write_bytes(payload)
            paths.append(str(f))
        sess.upload_files_tar(paths, "/dst", total_bytes=len(payload) * len(paths))
        return paths

    def test_text_batch_is_compressed(self):
        harness = _TarStreamHarness()
        sess = self._session(harness)
        try:
            self._batch(sess, harness, ["a.jsonl", "b.jsonl"])
            self.assertIn("tar -xzpf -", harness.chan.cmd)
            self.assertTrue(harness.is_gzip(), "文本批次该走压缩流")
            names, tf = harness.members()
            self.assertEqual(sorted(names), ["a.jsonl", "b.jsonl"])
            self.assertEqual(len(tf.extractfile("a.jsonl").read()), 4096)
            # 可压内容：上线字节远小于原始字节
            self.assertLess(len(harness.buf), 4096 * 2)
        finally:
            sess._executor.shutdown(wait=False)

    def test_already_compressed_batch_stays_plain(self):
        """一堆 mp4 再 gzip 一遍纯属白烧 CPU。"""
        harness = _TarStreamHarness()
        sess = self._session(harness)
        try:
            self._batch(sess, harness, ["a.mp4", "b.mp4"])
            self.assertIn("tar -xpf -", harness.chan.cmd)
            self.assertFalse(harness.is_gzip())
        finally:
            sess._executor.shutdown(wait=False)

    def test_no_remote_gzip_falls_back_to_plain(self):
        harness = _TarStreamHarness()
        sess = self._session(harness, has_gzip=False)
        try:
            self._batch(sess, harness, ["a.jsonl"])
            self.assertIn("tar -xpf -", harness.chan.cmd)
            self.assertFalse(harness.is_gzip())
        finally:
            sess._executor.shutdown(wait=False)

    def test_progress_counts_original_bytes_not_wire_bytes(self):
        """压缩后通道字节远小于文件字节；进度必须按原始字节报，
        否则条子提前跑满、逐文件定位也全错。"""
        harness = _TarStreamHarness()
        sess = self._session(harness)
        try:
            src = Path(tempfile.mkdtemp())
            (src / "a.jsonl").write_bytes(b"x" * 8192)
            seen = []
            sess.upload_files_tar([str(src / "a.jsonl")], "/dst",
                                  total_bytes=8192,
                                  progress_cb=lambda d, t: seen.append(d))
            self.assertTrue(seen)
            self.assertEqual(max(seen), 8192)
            self.assertLess(len(harness.buf), 8192, "压缩流本身应该小得多")
        finally:
            sess._executor.shutdown(wait=False)


class TestUploadBatching(_Base):
    """面板决定"走 tar 单流还是逐文件"的分流逻辑。"""

    def _panel_with_session(self, has_tar=True):
        from concurrent.futures import Future
        panel = self._panel()

        class _Sess:
            host_config = None

            def __init__(self):
                self.tar_calls = []
                self.file_calls = []

            def submit(self, fn, *a, **k):
                fut = Future()
                try:
                    fut.set_result(fn(*a, **k))
                except Exception as e:      # pragma: no cover
                    fut.set_exception(e)
                return fut

            def remote_has_tar(self):
                return has_tar

            def upload_files_tar(self, paths, dst, total=0, cb=None):
                self.tar_calls.append((list(paths), dst))
                return []

            def upload_with_progress(self, local, remote, cb=None):
                self.file_calls.append((local, remote))

            def abort(self):
                pass

        sess = _Sess()
        panel._session = sess
        # 进度框/刷新都不参与本用例的判定
        panel._wait_future_with_progress = lambda *a, **k: None
        panel._refresh_upload_target = lambda *a, **k: None
        return panel, sess

    def _files(self, n):
        d = Path(tempfile.mkdtemp())
        out = []
        for i in range(n):
            p = d / f"f{i}.bin"
            p.write_bytes(b"x" * 16)
            out.append(str(p))
        return out

    def test_many_files_go_through_a_single_tar_stream(self):
        panel, sess = self._panel_with_session(has_tar=True)
        paths = self._files(5)
        panel._upload_paths(paths, "/dst", None)
        self.assertEqual(len(sess.tar_calls), 1, "5 个文件应该只有一条 tar 流")
        self.assertEqual(sess.tar_calls[0][0], paths)
        self.assertEqual(sess.file_calls, [], "不该再逐文件上传")

    def test_single_file_keeps_the_direct_path(self):
        """单文件走老路：进度和错误信息更直接，也省掉打包开销。"""
        panel, sess = self._panel_with_session(has_tar=True)
        panel._upload_paths(self._files(1), "/dst", None)
        self.assertEqual(sess.tar_calls, [])
        self.assertEqual(len(sess.file_calls), 1)

    def test_folder_drop_uses_tar_even_alone(self):
        """以前拖文件夹会直接报错（SFTP put 一个目录）；现在走 tar。"""
        panel, sess = self._panel_with_session(has_tar=True)
        d = Path(tempfile.mkdtemp())
        (d / "inner").mkdir()
        (d / "inner" / "x.txt").write_text("hi", encoding="utf-8")
        panel._upload_paths([str(d / "inner")], "/dst", None)
        self.assertEqual(len(sess.tar_calls), 1)
        self.assertEqual(sess.file_calls, [])

    def test_falls_back_per_file_when_remote_has_no_tar(self):
        panel, sess = self._panel_with_session(has_tar=False)
        paths = self._files(3)
        panel._upload_paths(paths, "/dst", None)
        self.assertEqual(sess.tar_calls, [])
        self.assertEqual(len(sess.file_calls), 3)


class TestSortPersistence(_Base):
    def test_invalid_key_falls_back_to_name(self):
        p = self._panel()
        p.set_sort("bogus", True)
        self.assertEqual(p.get_sort(), ("name", True))

    def test_sort_persists_across_panels(self):
        p = self._panel()
        p.set_sort("size", True)
        p2 = self._panel()
        self.assertEqual(p2.get_sort(), ("size", True))


class TestClipboardPasteBatch(_Base):
    """多文件粘贴上传必须合并为一个整体进度，而不是一个文件弹一个进度框。

    用户报告：远程一次粘贴多个文件时逐个显示进度。修复后普通文件在冲突
    解析完成后攒成一批、单次 _wait_future_with_progress（带 sizes 总量）。
    """

    def _paste_files(self, n_files, has_tar=False):
        """粘贴 n 个本地文件到假会话，返回 (带 sizes 的进度调用列表, 会话)。"""
        import remote_explorer_widget as rew
        p = self._panel()
        sess = _FakeSession(has_tar=has_tar)
        p._session = sess
        p._current_path = "/dst"

        src_dir = Path(tempfile.mkdtemp())
        paths = []
        for i in range(n_files):
            f = src_dir / f"f{i}.bin"
            f.write_bytes(b"x" * (i + 1))
            paths.append(("local", str(f)))

        progress_calls = []
        orig_wait = p._wait_future_with_progress

        def spy_wait(futures, label, tolerate_errors=False, sizes=None,
                     live=None, abort_sessions=None, on_bytes=None, cancellable=True):
            if sizes is not None:
                progress_calls.append((list(futures), list(sizes)))
                return  # futures 已即刻完成，无需真跑事件循环
            return orig_wait(futures, label, tolerate_errors=tolerate_errors,
                             sizes=sizes, live=live,
                             abort_sessions=abort_sessions, on_bytes=on_bytes, cancellable=cancellable)

        p._wait_future_with_progress = spy_wait
        p._populate_tree_root = lambda: None
        p._refresh_subtree_by_path = lambda path: None

        orig_items = rew.explorer_clipboard.effective_items
        rew.explorer_clipboard.effective_items = lambda: paths
        try:
            p._clipboard_paste_into("/dst")
        finally:
            rew.explorer_clipboard.effective_items = orig_items
        return progress_calls, sess

    def test_multi_file_paste_uses_one_tar_stream(self):
        """粘贴一批文件和拖进来一批是同一件事——都该走 tar 单流。"""
        progress_calls, sess = self._paste_files(3, has_tar=True)
        tar_calls = [a for n, a in sess.calls if n == "upload_files_tar"]
        self.assertEqual(len(tar_calls), 1, "3 个文件应合并成一条 tar 流")
        items, remote_dir = tar_calls[0][0], tar_calls[0][1]
        self.assertEqual(posixpath.basename(remote_dir), 'incoming')
        stage = posixpath.dirname(remote_dir)
        self.assertEqual(posixpath.dirname(stage), '/dst')
        self.assertTrue(posixpath.basename(stage).startswith('.stellar-replace-'))
        # 每项是 (本地路径, 归档名)，归档名取目标名（冲突改名后也对得上）
        self.assertEqual(sorted(arc for _src, arc in items),
                         ["f0.bin", "f1.bin", "f2.bin"])
        self.assertFalse([n for n, _a in sess.calls if n == "upload_with_progress"],
                         "走了 tar 就不该再逐文件上传")
        self.assertEqual(len(progress_calls), 1)

    def test_renamed_target_keeps_its_new_name_in_the_archive(self):
        """冲突改名成 "x (2).txt" 时，tar 里的归档名必须是改过的那个。"""
        p = self._panel()
        sess = _FakeSession(has_tar=True)
        p._wait_future_with_progress = lambda *a, **k: None
        src = Path(tempfile.mkdtemp()) / "x.txt"
        src.write_text("hi", encoding="utf-8")
        errors = p._upload_pairs(sess, [(str(src), "/dst/x (2).txt"),
                                        (str(src), "/dst/x (3).txt")], "/dst")
        self.assertEqual(errors, [])
        items = [a for n, a in sess.calls if n == "upload_files_tar"][0][0]
        self.assertEqual([arc for _s, arc in items], ["x (2).txt", "x (3).txt"])

    def test_multi_file_paste_falls_back_per_file_without_tar(self):
        progress_calls, sess = self._paste_files(3)

        uploads = [a for n, a in sess.calls if n == "upload_with_progress"]
        self.assertEqual(len(uploads), 3)
        self.assertEqual({os.path.basename(a[1]) for a in uploads}, {'f0.bin', 'f1.bin', 'f2.bin'})
        self.assertEqual({a[1] for n, a in sess.calls if n == 'rename'},
                         {'/dst/f0.bin', '/dst/f1.bin', '/dst/f2.bin'})
        # 核心断言：只有一个带总量的进度框，覆盖全部 3 个文件的字节数
        self.assertEqual(len(progress_calls), 1,
                         "多文件粘贴应合并为一个整体进度，而不是逐文件弹框")
        futures, sizes = progress_calls[0]
        self.assertEqual(len(futures), 3)
        self.assertEqual(sorted(sizes), [1, 2, 3])

    def test_single_file_paste_still_shows_progress(self):
        progress_calls, sess = self._paste_files(1)
        self.assertEqual(len(progress_calls), 1)
        futures, sizes = progress_calls[0]
        self.assertEqual(len(futures), 1)
        self.assertEqual(sizes, [1])


if __name__ == "__main__":
    unittest.main()
