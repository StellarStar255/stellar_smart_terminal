"""Explorer parent navigation uses real Qt shortcut dispatch and stays focus-scoped."""
import os
import sys

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6.QtCore import QEvent, Qt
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


def test_new_folder_shortcut_takes_priority_after_tree_click(explorer):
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
    for _ in range(100):
        index = tree.model().index(0, 0, tree.rootIndex())
        if index.data() == 'photos':
            break
        QTest.qWait(10)
    assert index.data() == 'photos'
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=tree.visualRect(index).center())
    mods = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
    QTest.keyClick(tree, Qt.Key.Key_N, mods)
    assert (directory / t('explorer.default_folder_name')).is_dir()
    assert not windows
    for _ in range(100):
        if isinstance(app.focusWidget(), QLineEdit):
            break
        QTest.qWait(10)
    editor = app.focusWidget()
    assert isinstance(editor, QLineEdit) and tree.isAncestorOf(editor)
    QTest.keyClick(editor, Qt.Key.Key_Escape)
    other.setFocus()
    QTest.keyClick(other, Qt.Key.Key_N, mods)
    assert windows == [True]
