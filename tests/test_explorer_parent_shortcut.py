"""Explorer parent navigation uses real Qt shortcut dispatch and stays focus-scoped."""
import os
import sys

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6.QtCore import QEvent, QPoint, Qt
from PyQt6.QtGui import QAction
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLineEdit, QVBoxLayout, QWidget

from explorer_widget import ExplorerPanel


@pytest.fixture
def explorer(tmp_path):
    app = QApplication.instance() or QApplication([])
    host = QWidget()
    layout = QVBoxLayout(host)
    panel = ExplorerPanel(theme={})
    other = QLineEdit()
    layout.addWidget(panel)
    layout.addWidget(other)
    child = tmp_path / 'project' / 'child'
    child.mkdir(parents=True)
    panel.set_root_path(str(child))
    host.show()
    host.activateWindow()
    app.processEvents()
    yield app, host, panel, other, child
    panel.model.setRootPath('')
    host.close()
    host.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def press_up(app, target, modifiers=None):
    target.setFocus()
    app.processEvents()
    assert app.focusWidget() is target
    if modifiers is None:
        modifiers = (Qt.KeyboardModifier.ControlModifier if sys.platform == 'darwin'
                     else Qt.KeyboardModifier.AltModifier)
    QTest.keyClick(target, Qt.Key.Key_Up, modifiers)
    app.processEvents()


@pytest.mark.parametrize('focus', ['tree_view', 'search_edit'])
def test_shortcut_navigates_to_parent(explorer, focus):
    app, host, panel, other, child = explorer
    press_up(app, getattr(panel, focus))
    assert os.path.realpath(panel._current_path) == os.path.realpath(child.parent)


def test_shortcut_does_not_navigate_from_another_panel(explorer):
    app, host, panel, other, child = explorer
    press_up(app, other)
    assert os.path.realpath(panel._current_path) == os.path.realpath(child)


def test_plain_up_does_not_navigate(explorer):
    app, host, panel, other, child = explorer
    press_up(app, panel.tree_view, Qt.KeyboardModifier.NoModifier)
    assert os.path.realpath(panel._current_path) == os.path.realpath(child)


def test_shortcut_at_filesystem_root_is_safe(explorer):
    app, host, panel, other, child = explorer
    root = os.path.abspath(os.sep)
    panel.set_root_path(root)
    press_up(app, panel.tree_view)
    assert os.path.realpath(panel._current_path) == os.path.realpath(root)
    assert not panel.up_btn.isEnabled()


@pytest.mark.parametrize('location', ['directory', 'file', 'blank', 'multi'])
def test_new_folder_shortcut_takes_priority_after_tree_click(explorer, location):
    from i18n import t

    app, host, panel, other, child = explorer
    directory = child / 'photos'
    directory.mkdir()
    action = QAction(host)
    action.setShortcut('Ctrl+Shift+N')
    host.addAction(action)
    windows = []
    action.triggered.connect(lambda: windows.append(True))
    tree = panel.tree_view
    report = child / 'report.txt'
    report.touch()
    for _ in range(100):
        directory_index = panel._proxy.mapFromSource(panel.model.index(str(directory)))
        file_index = panel._proxy.mapFromSource(panel.model.index(str(report)))
        if all(tree.visualRect(idx).isValid() for idx in (directory_index, file_index)):
            break
        QTest.qWait(10)
    target = child
    pos = tree.visualRect(file_index).center()
    modifiers = Qt.KeyboardModifier.NoModifier
    if location in ('directory', 'multi'):
        if location == 'multi':
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
            modifiers = Qt.KeyboardModifier.ControlModifier
        pos = tree.visualRect(directory_index).center()
        target = directory
    elif location == 'blank':
        tree.setCurrentIndex(directory_index)
        pos = tree.viewport().rect().bottomRight() - QPoint(2, 2)
        assert not tree.indexAt(pos).isValid()
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, modifiers, pos)
    if location == 'multi':
        assert len(tree.selectionModel().selectedRows()) == 2
    mods = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
    QTest.keyClick(tree, Qt.Key.Key_N, mods)
    assert (target / t('explorer.default_folder_name')).is_dir()
    assert not windows
    for _ in range(100):
        if isinstance(app.focusWidget(), QLineEdit):
            break
        QTest.qWait(10)
    editor = app.focusWidget()
    assert isinstance(editor, QLineEdit) and tree.isAncestorOf(editor)
    QTest.keyClick(editor, Qt.Key.Key_N, mods)
    assert not windows
    assert app.focusWidget() is editor
    assert editor.text() == t('explorer.default_folder_name')
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    other.setFocus()
    QTest.keyClick(other, Qt.Key.Key_N, mods)
    assert windows == [True]


@pytest.mark.parametrize('location', ['file', 'folder', 'blank'])
def test_folder_shortcut_after_clicking_nested_search_result(explorer, location):
    from i18n import t

    app, host, panel, _, root = explorer
    folder = root / 'collection'
    folder.mkdir()
    (folder / 'example.txt').touch()
    window_action = QAction(host)
    window_action.setShortcut('Ctrl+Shift+N')
    host.addAction(window_action)
    opened = []
    window_action.triggered.connect(lambda: opened.append(True))
    panel.search_edit.setText('collection' if location == 'folder' else 'example.txt')
    results = panel.search_results
    for _ in range(200):
        if results.count() and results.item(0).data(Qt.ItemDataRole.UserRole):
            break
        QTest.qWait(10)
    item = results.item(0)
    assert item is not None and item.data(Qt.ItemDataRole.UserRole)
    pos = results.visualItemRect(item).center()
    if location == 'blank':
        results.setCurrentItem(item)
        pos = results.viewport().rect().bottomRight() - QPoint(2, 2)
        assert results.itemAt(pos) is None
    QTest.mouseClick(results.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    QTest.keyClick(app.focusWidget(), Qt.Key.Key_N, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert not opened
    target = root if location == 'blank' else folder
    assert (target / t('explorer.default_folder_name')).is_dir()
    assert panel.tree_view.isVisible()
    for _ in range(100):
        if isinstance(app.focusWidget(), QLineEdit) and panel.tree_view.isAncestorOf(app.focusWidget()):
            break
        QTest.qWait(10)
    assert isinstance(app.focusWidget(), QLineEdit) and panel.tree_view.isAncestorOf(app.focusWidget())
    QTest.keyClick(app.focusWidget(), Qt.Key.Key_Escape)


def test_folder_waiting_for_layout_does_not_take_focus_back(explorer, monkeypatch):
    from PyQt6.QtCore import QRect
    from i18n import t

    app, _, panel, other, root = explorer
    tree = panel.tree_view
    tree.setFocus()
    app.processEvents()
    assert tree.hasFocus()
    with monkeypatch.context() as patch:
        patch.setattr(tree, 'visualRect', lambda index: QRect())
        panel._new_folder(str(root))
    assert (root / t('explorer.default_folder_name')).is_dir()
    other.setFocus()
    QTest.qWait(100)
    assert other.hasFocus()
    assert tree.state() != tree.State.EditingState


def check_rename_hit_area(tree, get_index):
    index = get_index()
    tree.setCurrentIndex(index)
    tree.scrollTo(index)
    QApplication.processEvents()
    index = get_index()
    rect = tree.visualRect(index)
    arrow = QPoint(rect.left() - tree.indentation() // 2, rect.center().y())
    name = QPoint(rect.left() + 12, rect.center().y())
    blank = QPoint(rect.right() - 5, rect.center().y())
    assert tree.indexAt(arrow) == index
    for _ in range(2):
        index = get_index()
        expanded = tree.isExpanded(index)
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=name)
        assert tree._rename_timer.isActive()
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=arrow)
        assert tree.isExpanded(index) != expanded
        assert not tree._rename_timer.isActive()
        if not expanded:
            # QFileSystemModel populates the children asynchronously.
            for _ in range(200):
                if tree.model().rowCount(get_index()) > 0:
                    break
                QTest.qWait(10)
            assert tree.model().rowCount(get_index()) > 0
            leaf = tree.model().index(0, 0, get_index())
            tree.setCurrentIndex(leaf)
            row = tree.visualRect(leaf)
            icon = QPoint(row.left() - tree.indentation() // 2, row.center().y())
            assert tree.indexAt(icon) == leaf
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=icon)
            assert not tree._rename_timer.isActive()
            tree.setCurrentIndex(get_index())
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=blank)
        assert not tree._rename_timer.isActive()
    QTest.qWait(QApplication.doubleClickInterval() + 120)
    assert tree.state() != tree.State.EditingState

    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=name)
    for _ in range((QApplication.doubleClickInterval() + 1000) // 10):
        if tree.state() == tree.State.EditingState:
            break
        QTest.qWait(10)
    editor = tree.findChild(QLineEdit)
    assert editor is not None and editor.isVisible()
    assert editor.text() == get_index().data()
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    assert tree.state() != tree.State.EditingState


def test_only_name_click_schedules_rename(explorer):
    _, _, panel, _, child = explorer
    branch = child / 'garden'
    branch.mkdir()
    (branch / 'leaf.txt').touch()
    tree = panel.tree_view

    def get_index():
        return panel._proxy.mapFromSource(panel.model.index(str(branch)))

    for _ in range(200):
        QTest.qWait(10)
        index = get_index()
        if index.isValid() and tree.visualRect(index).isValid():
            break
    check_rename_hit_area(tree, get_index)


def test_remote_only_name_click_schedules_rename():
    from types import SimpleNamespace
    from remote_explorer_widget import _RemoteTreeWidget, _RemoteItemDelegate, RemoteExplorerPanel
    from ssh_session import RemoteEntry
    app = QApplication.instance() or QApplication([])
    panel = SimpleNamespace()
    tree = panel._tree = _RemoteTreeWidget(panel)
    tree.set_mark_colors("#222222", "#ffffff", "#aaaaaa", "#666666")
    tree.setItemDelegate(_RemoteItemDelegate(panel, tree))
    folder = RemoteExplorerPanel._make_item(RemoteEntry('garden', '/garden', True))
    folder.takeChildren()
    folder.addChild(RemoteExplorerPanel._make_item(RemoteEntry('leaf.txt', '/garden/leaf.txt', False)))
    tree.addTopLevelItem(folder)
    tree.show()
    try:
        check_rename_hit_area(tree, lambda: tree.indexFromItem(folder))
    finally:
        tree.close()
        tree.deleteLater()
        app.sendPostedEvents(tree, QEvent.Type.DeferredDelete)
