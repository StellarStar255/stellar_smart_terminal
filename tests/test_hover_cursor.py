"""An ordinary hover can outlive AppKit's window resize gesture."""
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtWidgets import QApplication, QTreeView

from app import _cocoa_resize_recovery


_APP = None


@pytest.fixture
def hover(monkeypatch):
    global _APP
    _APP = QApplication.instance() or QApplication([])
    tree = QTreeView()
    tree.resize(360, 300)
    tree.show()
    _APP.processEvents()
    native = Mock()
    frame = object()
    native.frameResizeCursorFromPosition_inDirections_.return_value = frame
    native.currentCursor.return_value = frame
    monkeypatch.setitem(sys.modules, 'AppKit', SimpleNamespace(
        NSCursor=native, NSCursorFrameResizeDirectionsAll=3,
        **{'NSCursorFrameResizePosition' + edge: i for i, edge in enumerate(
            ('TopLeft', 'TopRight', 'BottomLeft', 'BottomRight', 'Left', 'Right', 'Top', 'Bottom'))}))
    monkeypatch.setattr(QApplication, 'platformName', lambda: 'cocoa')
    monkeypatch.setattr(QApplication, 'applicationState', lambda: Qt.ApplicationState.ApplicationActive)
    event = Mock()
    event.buttons.return_value = Qt.MouseButton.NoButton
    event.position.return_value = QPointF(80, 90)
    try:
        yield _cocoa_resize_recovery(), tree.viewport(), event, native
    finally:
        tree.close()


def test_stale_resize_cursor_recovers_inside_tree(hover):
    recover, viewport, event, native = hover
    recover(viewport, event)
    native.arrowCursor().set.assert_called_once_with()


@pytest.mark.parametrize('case', ['edge', 'drag', 'override', 'split', 'text', 'other native'])
def test_preserve_intentional_cursor(hover, case, monkeypatch):
    recover, viewport, event, native = hover
    if case == 'edge':
        event.position.return_value = QPointF(1, 90)
    elif case == 'drag':
        event.buttons.return_value = Qt.MouseButton.LeftButton
    elif case == 'override':
        monkeypatch.setattr(QApplication, 'overrideCursor', lambda: object())
    elif case == 'split':
        viewport.setCursor(Qt.CursorShape.SplitHCursor)
    elif case == 'text':
        viewport.setCursor(Qt.CursorShape.IBeamCursor)
    else:
        native.currentCursor.return_value = object()
    recover(viewport, event)
    native.arrowCursor().set.assert_not_called()


def test_main_window_defaults_do_not_inherit_a_resize_cursor(monkeypatch):
    import main_window

    global _APP
    _APP = QApplication.instance() or QApplication([])
    # Keep the actual Qt platform and the native event hooks unchanged.
    app = Mock(wraps=QApplication)
    app.platformName.return_value = 'cocoa'
    monkeypatch.setattr(main_window, 'QApplication', app)
    window = main_window.MainWindow()
    try:
        # An inherited arrow and an explicit one look identical to cursor()
        # until the native window has retained a different shape.
        window.setCursor(Qt.CursorShape.SizeFDiagCursor)
        for area in (window.centralWidget(), window.statusBar(), window.tab_widget):
            assert area.cursor().shape() == Qt.CursorShape.ArrowCursor
        assert window.main_splitter.handle(1).cursor().shape() == Qt.CursorShape.SplitHCursor
    finally:
        window.close()
        window.deleteLater()
