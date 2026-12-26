"""本地 Explorer 深层目录的可读性改造（不碰真实网络/系统设置）。

用户反馈：多层级文件树"有点丑、不直观"——截图里近一半的行是 .DS_Store，
六层缩进又没有任何视觉线索。这里覆盖三项：
- 系统垃圾文件独立过滤（跟「显示隐藏文件」是两回事）
- 缩进参考线（每层一条竖线）
- 双击目录 = 进入那一层（换根），而不是把树越展越深

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_explorer_tree_readability.py
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import app_config
        self._tmp_cfg = Path(tempfile.mkdtemp()) / "cfg.json"
        self._orig = app_config.get_config_path
        app_config.get_config_path = lambda: self._tmp_cfg
        self._tmp = tempfile.TemporaryDirectory()
        self._panels = []

    def tearDown(self):
        import app_config
        # 先彻底销毁面板再删临时目录：QFileSystemModel 的监视器还盯着那些
        # 目录时把目录删掉，Qt 会在半销毁的对象上触发回调直接 abort
        # （test_editor_tabs 里踩过同一个坑）。
        from PyQt6.QtCore import QEvent
        for p in self._panels:
            try:
                p.model.setRootPath("")
                p.setParent(None)
                p.deleteLater()
            except RuntimeError:
                pass
        for _ in range(5):
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()
        app_config.get_config_path = self._orig
        self._tmp.cleanup()

    def _panel(self):
        from explorer_widget import ExplorerPanel
        p = ExplorerPanel(theme={})
        p.refresh = lambda: None
        self._panels.append(p)
        return p

    def assertSamePath(self, a, b, msg=None):   # noqa: N802 — 与 unittest 同风格
        """路径比较必须归一化：Windows 上 Qt 给的是正斜杠长路径，而 Python
        的 tempfile 给的是反斜杠 + RUNNER~1 这种 8.3 短名，直接比必然不等
        （CI 上实翻过）。realpath 负责展开短名，normcase 抹平大小写。"""
        def norm(x):
            return os.path.normcase(os.path.realpath(str(x))).replace("\\", "/")
        self.assertEqual(norm(a), norm(b), msg)


class TestJunkFilter(_Base):
    def _proxy(self):
        from explorer_widget import _DotFileProxy
        return _DotFileProxy

    def test_junk_names_recognised(self):
        is_junk = self._proxy().is_junk
        for name in ('.DS_Store', 'Thumbs.db', 'desktop.ini', '__pycache__',
                     '._resources', 'module.pyc'):
            self.assertTrue(is_junk(name), name)

    def test_real_dotfiles_are_not_junk(self):
        """开着「显示隐藏文件」是为了看这些，不能被垃圾过滤连坐。"""
        is_junk = self._proxy().is_junk
        for name in ('.gitignore', '.env', '.gitlab-ci.yml', '.git',
                     'application.yml', 'pom.xml'):
            self.assertFalse(is_junk(name), name)

    def test_dotfiles_hidden_by_default_and_preference_restored(self):
        panel = self._panel()
        self.assertFalse(panel.is_showing_hidden())
        self.assertTrue(panel._proxy._hide_dot)
        panel.set_show_hidden(True)
        reopened = self._panel()
        self.assertTrue(reopened.is_showing_hidden())
        reopened.set_show_hidden(False)
        self.assertFalse(self._panel().is_showing_hidden())

    def test_toggle_persists_and_reaches_the_proxy(self):
        import app_config
        p = self._panel()
        self.assertTrue(p.is_hiding_junk(), "默认隐藏")
        p.set_hide_junk(False)
        self.assertFalse(p.is_hiding_junk())
        self.assertFalse(p._proxy._hide_junk)
        self.assertIs(app_config.read_config().get(p.CONFIG_KEY_HIDE_JUNK),
                      False)
        p2 = self._panel()
        self.assertFalse(p2.is_hiding_junk(), "重开面板要记得上次的选择")

    def test_junk_rows_really_disappear_from_the_tree(self):
        """不只是分类函数对——模型里真的不能再出现这些行。"""
        p = self._panel()
        root = Path(self._tmp.name)
        (root / ".DS_Store").write_bytes(b"junk")
        (root / ".gitignore").write_text("x", encoding="utf-8")
        (root / "pom.xml").write_text("x", encoding="utf-8")
        p.set_show_hidden(True)
        p.set_root_path(str(root))

        def visible_names():
            src_root = p.model.index(str(root))
            proxy_root = p._proxy.mapFromSource(src_root)
            return {p._proxy.fileName(p._proxy.index(r, 0, proxy_root))
                    for r in range(p._proxy.rowCount(proxy_root))}

        def wait_until(pred, timeout=8.0):
            # QFileSystemModel 在后台线程读目录：固定跑几轮 processEvents 在
            # CI 的慢机器上会一行都还没到（macOS runner 上真翻过车），要带截止等
            import time as _time
            deadline = _time.monotonic() + timeout
            while _time.monotonic() < deadline:
                self.app.processEvents()
                if pred():
                    return True
                _time.sleep(0.02)
            return pred()

        wait_until(lambda: len(visible_names()) >= 2)
        names = visible_names()
        self.assertNotIn(".DS_Store", names, "垃圾行该被过滤掉")
        self.assertIn(".gitignore", names, "真隐藏文件不能被连坐")
        self.assertIn("pom.xml", names)

        p.set_hide_junk(False)
        wait_until(lambda: ".DS_Store" in visible_names())
        self.assertIn(".DS_Store", visible_names(), "关掉开关就该看得见")

    def test_filtered_ancestor_keeps_open_directory_as_view_root(self):
        from PyQt6.QtTest import QTest

        panel = self._panel()
        base = Path(self._tmp.name)
        for ancestor in ('.workspace', '__pycache__'):
            nested = base / ancestor / 'project'
            nested.mkdir(parents=True)
            (nested / 'notes.md').touch()
            (nested / '.hidden').touch()
            panel.set_root_path(str(base))
            panel.set_show_hidden(False)
            panel.set_root_path(str(nested))
            tree = panel.tree_view
            self.assertTrue(tree.rootIndex().isValid())
            self.assertSamePath(tree.model().filePath(tree.rootIndex()), nested)
            for _ in range(200):
                if tree.model().rowCount(tree.rootIndex()):
                    break
                QTest.qWait(10)
            self.assertEqual([tree.model().index(i, 0, tree.rootIndex()).data()
                              for i in range(tree.model().rowCount(tree.rootIndex()))], ['notes.md'])
            panel.set_root_path(str(base))
            self.assertFalse(panel._proxy.mapFromSource(panel.model.index(str(nested.parent))).isValid())

    def test_junk_hidden_independently_of_hidden_files(self):
        """两个开关互不影响：显示隐藏文件时 .DS_Store 仍该被挡掉。"""
        p = self._panel()
        p.set_show_hidden(True)
        self.assertTrue(p._proxy._hide_junk)
        self.assertFalse(p._proxy._hide_dot)


class TestFileListLayout(_Base):
    def test_scrollbar_insets_keep_full_drag_target(self):
        from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
        from PyQt6.QtGui import QEnterEvent, QHoverEvent
        from PyQt6.QtTest import QTest

        panel = self._panel()
        root = Path(self._tmp.name)
        for i in range(60):
            name = f"chapter-{i:02d}-" + "orchard-" * 6 + ".txt"
            (root / name).touch()
            panel.search_results.addItem("garden/" * 15 + name)
        panel.set_root_path(str(root))
        panel.resize(280, 400)
        panel.show()
        tree = panel.tree_view
        # Wait for this directory, not a transient scrollbar from the
        # previous root while QFileSystemModel is loading asynchronously.
        for _ in range(500):
            if tree.model().rowCount(tree.rootIndex()) == 60 and tree.verticalScrollBar().isVisible():
                break
            QTest.qWait(10)
        self.assertEqual(tree.model().rowCount(tree.rootIndex()), 60)

        for view in panel.file_lists:
            tree.setVisible(view is tree)
            view.show()
            for bg, color in (('#171729', '#555577'), ('#eeeeff', '#ababbb')):
                panel.apply_theme({'bg_dark': bg, 'border': color, 'text_dim': '#82839c'})
                self.app.processEvents()
                # The asynchronous model can reset the header as rows arrive.
                # Establish overflow after layout, even at large system font sizes.
                if view is tree:
                    tree.header().setStretchLastSection(False)
                    tree.setColumnWidth(0, max(700, tree.width() * 2))
                for _ in range(500):
                    if view.horizontalScrollBar().isVisible() and view.verticalScrollBar().isVisible():
                        break
                    QTest.qWait(10)
                for bar in (view.verticalScrollBar(), view.horizontalScrollBar()):
                    vertical = bar.orientation() == Qt.Orientation.Vertical
                    with self.subTest(view=view.objectName(), bg=bg, vertical=vertical):
                        self.assertTrue(bar.isVisible())
                        self.assertEqual(bar.width() if vertical else bar.height(), 10)
                        bar.setValue(0)

                        def point(cross, along):
                            return QPoint(cross, along) if vertical else QPoint(along, cross)

                        self.app.sendEvent(bar, QEvent(QEvent.Type.Leave))
                        image = bar.grab().toImage()
                        scale = image.devicePixelRatio()
                        pixels = [image.pixelColor(point(int((i + .5) * scale), int(10 * scale))).name()
                                  for i in range(10)]
                        self.assertEqual(pixels, [bg] * 2 + [color] * 6 + [bg] * 2)
                        pos = QPointF(point(5, 10))
                        self.app.sendEvent(bar, QEnterEvent(pos, pos, bar.mapToGlobal(pos)))
                        self.app.sendEvent(bar, QHoverEvent(QEvent.Type.HoverMove, pos, QPointF()))
                        hover = bar.grab().toImage()
                        self.assertEqual(hover.pixelColor(point(int(5 * scale), int(10 * scale))).name(),
                                         '#82839c')
                        QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=point(1, 10))
                        self.assertTrue(bar.isSliderDown())
                        QTest.mouseMove(bar, point(1, 55))
                        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=point(1, 55))
                        self.assertGreater(bar.value(), 0)

    def test_hover_shows_full_elided_file_and_folder_names(self):
        from html import escape
        from unittest.mock import patch
        from PyQt6.QtCore import QEvent
        from PyQt6.QtGui import QHelpEvent, QTextDocument
        from PyQt6.QtTest import QTest

        root = Path(self._tmp.name)
        folder = root / ("catalog-" * 5 + "索引 & notes")
        folder.mkdir()
        document = folder / ("chapter-" * 5 + "附录 & glossary.md")
        document.touch()
        short = root / "a.md"
        short.touch()
        panel = self._panel()
        panel.set_root_path(str(root))
        tree = panel.tree_view
        panel.resize(240, 360)
        panel.show()

        def index_for(path):
            return tree.model().mapFromSource(panel.model.index(str(path)))

        tree.expand(index_for(folder))
        for _ in range(200):
            if tree.visualRect(index_for(document)).isValid():
                break
            QTest.qWait(10)

        def hover(path):
            row = tree.visualRect(index_for(path)).intersected(tree.viewport().rect())
            self.assertTrue(row.isValid())
            pos = row.center()
            self.assertEqual(tree.indexAt(pos), index_for(path))
            event = QHelpEvent(QEvent.Type.ToolTip, pos, tree.viewport().mapToGlobal(pos))
            self.app.sendEvent(tree.viewport(), event)

        with patch("explorer_widget.QToolTip.showText") as show:
            for width in (240, 1200, 240):
                tree.setFixedWidth(width)
                panel.resize(width, 360)
                self.app.processEvents()
                for path in (folder, document, short):
                    show.reset_mock()
                    hover(path)
                    if width == 240 and path != short:
                        show.assert_called_once()
                        args = show.call_args.args
                        self.assertIn(escape(path.name), args[1])
                        self.assertIs(args[2], tree.viewport())
                        tip = QTextDocument()
                        tip.setHtml(args[1])
                        tip.setTextWidth(80)
                        tip.documentLayout().documentSize()
                        self.assertEqual(tip.toPlainText(), path.name)
                        self.assertEqual(tip.firstBlock().layout().lineCount(), 1)
                    else:
                        show.assert_not_called()

    def test_file_marks_scale_with_font_and_fit_the_gutter(self):
        from PyQt6.QtCore import QRect, Qt
        from PyQt6.QtGui import QFont, QImage, QPainter

        panel = self._panel()
        root = Path(self._tmp.name)
        names = ('setup.sh', 'sample.py', 'README.md', 'sample.json', 'notes.txt')
        for name in names:
            (root / name).touch()
        panel.set_root_path(str(root))
        tree = panel.tree_view
        previous = {}
        for size in (11, 16, 24, 32):
            font = QFont(tree.font())
            font.setPixelSize(size)
            tree.setFont(font)
            self.app.processEvents()
            slot = QRect(0, 0, tree.indentation(), tree.fontMetrics().height() + 8)
            for name in names:
                with self.subTest(size=size, name=name):
                    index = tree.model().mapFromSource(panel.model.index(str(root / name)))
                    self.assertTrue(index.isValid())
                    image = QImage(slot.size(), QImage.Format.Format_ARGB32_Premultiplied)
                    image.fill(Qt.GlobalColor.transparent)
                    with QPainter(image) as painter:
                        tree.drawBranches(painter, slot, index)
                    ink = [(x, y) for x in range(image.width()) for y in range(image.height())
                           if image.pixelColor(x, y).alpha() > 32]
                    self.assertTrue(ink)
                    self.assertTrue(all(0 < x < slot.right() and 0 < y < slot.bottom() for x, y in ink))
                    height = max(y for x, y in ink) - min(y for x, y in ink) + 1
                    self.assertGreater(height, previous.get(name, 0))
                    previous[name] = height

    def test_remote_and_local_rows_render_the_same_marks_at_shared_zoom(self):
        from PyQt6.QtCore import QRect, Qt
        from PyQt6.QtGui import QImage, QPainter
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QStyleOptionViewItem
        from explorer_common import style_file_list
        from remote_explorer_widget import RemoteExplorerPanel
        from ssh_session import RemoteEntry

        local = self._panel()
        remote = RemoteExplorerPanel()
        self.addCleanup(remote.deleteLater)
        root = Path(self._tmp.name)
        names = ('chapters', 'index.py', 'catalog.json', '.gitignore', 'notes.txt')
        for name in names:
            folder = name == 'chapters'
            if folder:
                (root / name).mkdir()
            else:
                (root / name).touch()
            entry = RemoteEntry(name, '/catalog/' + name, folder)
            remote._tree.addTopLevelItem(remote._make_item(entry))
        local.set_show_hidden(True)
        loaded = []
        local.model.directoryLoaded.connect(loaded.append)
        local.set_root_path(str(root))
        for _ in range(100):
            if any(os.path.normcase(os.path.realpath(path)) ==
                   os.path.normcase(os.path.realpath(root)) for path in loaded):
                break
            QTest.qWait(10)
        else:
            self.fail(f"File system model did not load {root}")
        remote._stack.setCurrentWidget(remote._tree_page)
        for panel in (local, remote):
            panel.resize(400, 450)
            panel.show()
        for background in ('#212121', '#fafafa'):
            for panel in (local, remote):
                panel.apply_theme({'bg_dark': background})
            for size in (13, 24):
                for tree in (local.tree_view, remote._tree):
                    style_file_list(tree, font_size=size)
                self.app.processEvents()
                for row, name in enumerate(names):
                    with self.subTest(name=name, size=size, background=background):
                        item = remote._tree.topLevelItem(row)
                        self.assertEqual(item.text(0), name)
                        indexes = (local._proxy.mapFromSource(local.model.index(str(root / name))),
                                   remote._tree.indexFromItem(item))
                        images = []
                        heights = []
                        for tree, index in zip((local.tree_view, remote._tree), indexes):
                            self.assertTrue(index.isValid())
                            self.assertEqual(tree.font().pixelSize(), size)
                            heights.append(tree.visualRect(index).height())
                            rect = QRect(0, 0, tree.indentation(), heights[-1])
                            image = QImage(rect.size(), QImage.Format.Format_ARGB32_Premultiplied)
                            image.fill(Qt.GlobalColor.transparent)
                            with QPainter(image) as painter:
                                tree.drawBranches(painter, rect, index)
                            images.append(image)
                        self.assertEqual(heights[0], heights[1])
                        self.assertEqual(images[0].size(), images[1].size())
                        # Qt can rasterize equivalent glyph outlines slightly differently
                        # depending on which view first populates the font engine cache.
                        pixels = [
                            [image.pixel(x, y) for y in range(image.height()) for x in range(image.width())]
                            for image in images
                        ]
                        ink = sum(pixel >> 24 for pixel in pixels[0])
                        error = sum(max(abs(((a >> shift) & 255) - ((b >> shift) & 255))
                                        for shift in (0, 8, 16, 24))
                                    for a, b in zip(*pixels))
                        self.assertGreater(ink, 0)
                        self.assertLessEqual(error, ink * 0.01, f"{name}, {size}px, {background}")
                        if name.startswith('.'):
                            option = QStyleOptionViewItem()
                            remote._tree.itemDelegate().initStyleOption(option, indexes[1])
                            self.assertEqual(option.palette.color(option.palette.ColorRole.Text),
                                             local.model.hidden_color)

    def test_folders_stay_first_and_rows_fit_the_display_font(self):
        from PyQt6.QtWidgets import QStyleOptionViewItem
        from PyQt6.QtTest import QTest
        from PyQt6.QtCore import Qt
        root = Path(self._tmp.name)
        for name in ('apples', 'pears'):
            (root / name).mkdir()
        for name in ('catalog.py', '.settings.json', '索引.md'):
            (root / name).write_text('sample')
        p = self._panel()
        p.set_show_hidden(True)
        p.resize(350, 400)
        p.show()
        p.set_root_path(str(root))
        tree = p.tree_view
        for desc in (False, True):
            p.set_sort('name', desc)
            expected_folders = sorted(['apples', 'pears'], reverse=desc)
            for _ in range(100):
                self.app.processEvents()
                if tree.model().rowCount(tree.rootIndex()) == 5:
                    folders = [tree.model().index(i, 0, tree.rootIndex()).data() for i in range(2)]
                    if folders == expected_folders:
                        break
                QTest.qWait(10)
            rows = [tree.model().index(i, 0, tree.rootIndex()) for i in range(5)]
            names = [row.data(Qt.ItemDataRole.DisplayRole) for row in rows]
            self.assertEqual(names[:2], expected_folders)
            self.assertEqual(set(names[2:]), {'catalog.py', '.settings.json', '索引.md'})
            for row in rows:
                option = QStyleOptionViewItem()
                option.initFrom(tree)
                tree.itemDelegate().initStyleOption(option, row)
                height = tree.visualRect(row).height()
                self.assertGreaterEqual(height, option.fontMetrics.height() + 8)
                self.assertLessEqual(height, option.fontMetrics.height() + 14)


class TestIndentGuides(_Base):
    """参考线的几何：每个祖先层一条，等距递增。

    只测纯计算，不去 patch QTreeView.drawRow —— 给 sip 类打方法补丁会污染
    整个进程的方法表，后面用到嵌套事件循环的用例会直接 abort（实测踩过）。
    """

    def _deep_index(self, panel):
        root = Path(self._tmp.name)
        deep = root / "src" / "main" / "resources"
        deep.mkdir(parents=True)
        (deep / "application.yml").write_text("a: 1", encoding="utf-8")
        panel.set_root_path(str(root))
        for _ in range(20):
            self.app.processEvents()
        idx = panel.model.index(str(deep / "application.yml"))
        return panel._proxy.mapFromSource(idx)

    def test_one_guide_per_ancestor_level(self):
        p = self._panel()
        idx = self._deep_index(p)
        step = p.tree_view.indentation()
        xs = p.tree_view.indent_guide_xs(idx, 0)
        # src / main / resources 三层祖先 → 三条线
        self.assertEqual(xs, [step // 2, step + step // 2, 2 * step + step // 2])

    def test_top_level_row_has_no_guides(self):
        p = self._panel()
        root = Path(self._tmp.name)
        (root / "pom.xml").write_text("x", encoding="utf-8")
        p.set_root_path(str(root))
        for _ in range(20):
            self.app.processEvents()
        idx = p._proxy.mapFromSource(p.model.index(str(root / "pom.xml")))
        self.assertEqual(p.tree_view.indent_guide_xs(idx, 0), [],
                         "根下第一层不该画线")

    def test_guides_follow_the_row_offset(self):
        p = self._panel()
        idx = self._deep_index(p)
        step = p.tree_view.indentation()
        self.assertEqual(p.tree_view.indent_guide_xs(idx, 10),
                         [10 + step // 2, 10 + step + step // 2,
                          10 + 2 * step + step // 2])

    def test_theme_sets_a_guide_colour(self):
        p = self._panel()
        self.assertIsNotNone(p.tree_view._indent_guide_color,
                             "主题应用后要有参考线颜色，否则根本不画")


class TestDoubleClickEntersFolder(_Base):
    """双击目录的行为可选；无论哪种模式，都必须有路回上一级。

    用户实测：第一版默认换根、面板里又没有「上一级」，人直接被困在
    子目录里出不来。
    """

    def test_expands_in_place_when_disabled(self):
        p = self._panel()
        root = Path(self._tmp.name)
        sub = root / "aiem-arranger"
        sub.mkdir()
        p.set_root_path(str(root))
        self.app.processEvents()

        p.set_double_click_enter(False)
        idx = p._proxy.mapFromSource(p.model.index(str(sub)))
        p._on_double_click(idx)
        self.assertSamePath(p._current_path, root, "取消勾选后不换根")
        self.assertTrue(p.tree_view.isExpanded(idx), "取消勾选后双击应就地展开")

    def test_double_click_folder_changes_root_by_default(self):
        p = self._panel()
        self.assertTrue(p.is_double_click_enter())
        root = Path(self._tmp.name)
        sub = root / "aiem-arranger"
        sub.mkdir()
        p.set_root_path(str(root))
        self.app.processEvents()

        idx = p._proxy.mapFromSource(p.model.index(str(sub)))
        p._on_double_click(idx)
        self.assertSamePath(p._current_path, sub,
                            "新配置默认双击进入目录")

    def test_toggle_persists(self):
        p = self._panel()
        p.set_double_click_enter(False)
        p2 = self._panel()
        self.assertFalse(p2.is_double_click_enter())
        p2.set_double_click_enter(True)
        self.assertTrue(self._panel().is_double_click_enter())

    def test_go_up_gets_out_of_a_subfolder(self):
        p = self._panel()
        p.set_double_click_enter(True)
        root = Path(self._tmp.name)
        sub = root / "aiem-arranger" / "src"
        sub.mkdir(parents=True)
        p.set_root_path(str(sub))
        self.app.processEvents()

        self.assertTrue(p.go_up())
        self.assertSamePath(p._current_path, sub.parent, "得能退回上一级")
        self.assertTrue(p.up_btn.isEnabled())

    def test_parent_dir_stops_at_the_filesystem_root(self):
        """根的判定要在两个平台都对：Windows 上 "C:\\" 先 rstrip 再 dirname
        会得到空串，把根当成还能再往上退（CI 实翻过）。"""
        from explorer_widget import ExplorerPanel
        fs_root = os.path.abspath(os.sep)
        self.assertIsNone(ExplorerPanel._parent_dir(fs_root))
        self.assertIsNone(ExplorerPanel._parent_dir(""))
        # 带尾分隔符的普通目录仍应正常回退，且不会退到自己
        d = os.path.join(self._tmp.name, "sub")
        os.makedirs(d, exist_ok=True)
        self.assertSamePath(ExplorerPanel._parent_dir(d + os.sep),
                            self._tmp.name)

    def test_up_button_disabled_at_filesystem_root(self):
        p = self._panel()
        p.set_root_path(os.path.abspath(os.sep))
        self.app.processEvents()
        self.assertFalse(p.go_up(), "已经在根上，没得可退")
        self.assertFalse(p.up_btn.isEnabled(), "点了没反应的按钮该置灰")

    def test_double_click_file_still_opens_it(self):
        p = self._panel()
        root = Path(self._tmp.name)
        f = root / "pom.xml"
        f.write_text("<project/>", encoding="utf-8")
        p.set_root_path(str(root))
        self.app.processEvents()

        opened = []
        p.file_edit_requested.connect(lambda path, line: opened.append(path))
        idx = p._proxy.mapFromSource(p.model.index(str(f)))
        p._on_double_click(idx)
        self.assertEqual(len(opened), 1)
        self.assertSamePath(opened[0], f)
        self.assertSamePath(p._current_path, root, "打开文件不该换根")


if __name__ == "__main__":
    unittest.main()


class TestBreadcrumb(_Base):
    """面包屑：当前目录亮色、上级可点、宽度不够从左边折叠。

    第一版是一行 11px 暗字长路径，用户评价"根本看不清、很难看"。
    """

    def _deep_panel(self):
        p = self._panel()
        root = Path(self._tmp.name)
        deep = root / "aiem-arranger" / "src" / "main" / "java" / "com"
        deep.mkdir(parents=True)
        p.setFixedWidth(430)
        p.set_root_path(str(deep))
        for _ in range(10):
            self.app.processEvents()
        return p, deep

    def test_segments_end_at_the_current_folder(self):
        p, deep = self._deep_panel()
        names = [n for n, _ in p.breadcrumb.segments()]
        self.assertEqual(names[-5:],
                         ["aiem-arranger", "src", "main", "java", "com"])

    def test_narrow_panel_collapses_from_the_left(self):
        p, _deep = self._deep_panel()
        shown = p.breadcrumb.visible_segments(200)
        self.assertIsNone(shown[0][0], "放不下时开头要有折叠标记")
        self.assertEqual(shown[-1][0], "com", "当前目录永远保留")
        wide = [n for n, _ in p.breadcrumb.visible_segments(900)]
        self.assertGreater(len(wide), len(shown), "宽了就该多露几段")

    def test_every_shown_segment_keeps_its_full_name(self):
        """宁可少显示几段，也不要把名字挤成 aie…ger 那种认不出的样子。"""
        from PyQt6.QtGui import QFontMetrics
        p, _deep = self._deep_panel()
        cb = p.breadcrumb
        fm = QFontMetrics(cb.font())
        shown = cb.visible_segments(430)
        total = sum(fm.horizontalAdvance(n or "…") + cb._seg_overhead()
                    for n, _ in shown)
        self.assertLessEqual(total, 430, "算进去的段宽必须真的放得下")

    def test_clicking_a_segment_navigates_there(self):
        p, deep = self._deep_panel()
        target = None
        for name, full in p.breadcrumb.segments():
            if name == "src":
                target = full
        p.breadcrumb.path_selected.emit(target)
        self.app.processEvents()
        self.assertSamePath(p._current_path, target, "点上级段要跳过去")

    def test_full_path_in_tooltip(self):
        p, deep = self._deep_panel()
        self.assertSamePath(p.breadcrumb.toolTip(), deep)


class TestPathBar(_Base):
    """手敲路径仍然可用：双击面包屑切成输入框，回车跳转、Esc 取消。"""

    def test_double_click_switches_to_edit(self):
        p = self._panel()
        p.set_root_path(self._tmp.name)
        self.app.processEvents()
        # 面板本身没 show，子控件的 isVisible() 恒为 False —— 看显隐状态用
        # isHidden()（这个坑前面在传输窗口的按钮上踩过一次）
        p._begin_path_edit()
        self.assertFalse(p.path_edit.isHidden())
        self.assertTrue(p.breadcrumb.isHidden())
        p._end_path_edit()
        self.assertTrue(p.path_edit.isHidden())
        self.assertFalse(p.breadcrumb.isHidden())

    def test_shows_current_folder(self):
        p = self._panel()
        root = Path(self._tmp.name)
        sub = root / "com"
        sub.mkdir()
        p.set_root_path(str(sub))
        self.app.processEvents()
        self.assertSamePath(p.path_edit.text(), sub)
        self.assertSamePath(p.breadcrumb.toolTip(), sub,
                            "完整路径要能在 tooltip 里看到（栏太窄会折叠）")

    def test_follows_navigation(self):
        p = self._panel()
        root = Path(self._tmp.name)
        sub = root / "com" / "aiem"
        sub.mkdir(parents=True)
        p.set_root_path(str(sub))
        self.app.processEvents()
        p.go_up()
        self.assertSamePath(p.path_edit.text(), sub.parent,
                            "退上一级后路径栏要跟着变")
        self.assertEqual(p.breadcrumb.segments()[-1][0], sub.parent.name,
                         "面包屑也要跟着变")

    def test_enter_navigates_to_a_typed_path(self):
        p = self._panel()
        root = Path(self._tmp.name)
        target = root / "resources"
        target.mkdir()
        p.set_root_path(str(root))
        self.app.processEvents()
        p.path_edit.setText(str(target))
        p._on_path_edited()
        self.assertSamePath(p._current_path, target)

    def test_bad_path_is_reverted_not_swallowed(self):
        p = self._panel()
        root = Path(self._tmp.name)
        p.set_root_path(str(root))
        self.app.processEvents()
        p.path_edit.setText(str(root / "does-not-exist"))
        p._on_path_edited()
        self.assertSamePath(p._current_path, root, "无效路径不该换根")
        self.assertSamePath(p.path_edit.text(), root, "文字要还原回真实路径")
