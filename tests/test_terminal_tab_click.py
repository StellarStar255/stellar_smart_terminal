"""Exercise release-based tab selection even on platforms that select on press."""
import pytest
from PyQt6.QtCore import QEvent, QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QProxyStyle, QStyle, QTabWidget, QWidget

from widgets import DetachableTabBar


class ReleaseStyle(QProxyStyle):
    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.StyleHint.SH_TabBar_SelectMouseType:
            return QEvent.Type.MouseButtonRelease.value
        return super().styleHint(hint, option, widget, returnData)


@pytest.fixture
def tabs():
    app = QApplication.instance() or QApplication([])
    window = QTabWidget()
    bar = DetachableTabBar(window)
    window.setTabBar(bar)
    style = ReleaseStyle()
    style.setParent(bar)
    bar.setStyle(style)
    bar.setExpanding(False)
    window.addTab(QWidget(), 'Long project name for a running command')
    window.addTab(QWidget(), 'Shell')
    window.addTab(QWidget(), 'Logs')
    window.resize(800, 300)
    window.show()
    app.processEvents()
    yield window
    window.close()
    window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('case', ['edge', 'rename', 'normal', 'far', 'removed', 'disabled'])
def test_click_target_on_release(tabs, case):
    bar = tabs.tabBar()
    target = tabs.widget(1)
    rect = bar.tabRect(1)
    point = rect.center()
    if case == 'edge':
        point.setY(rect.bottom())
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=point)
    assert tabs.currentIndex() == 0
    if case == 'rename':
        cursor = bar.mapToGlobal(point)
        tabs.setTabText(0, 'A')
        point = bar.mapFromGlobal(cursor)
        assert bar.tabAt(point) != 1
    elif case == 'edge':
        point += QPoint(0, 2)
        assert bar.tabAt(point) == -1
    elif case == 'far':
        point += QPoint(0, rect.height() + QApplication.startDragDistance())
    elif case == 'removed':
        tabs.removeTab(1)
    elif case == 'disabled':
        tabs.setTabEnabled(1, False)
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=point)
    if case in ('edge', 'rename', 'normal'):
        assert tabs.currentWidget() is target
    else:
        assert tabs.currentIndex() == 0


def test_rename_and_drag_do_not_leave_pending_click(tabs):
    bar = tabs.tabBar()
    renamed, dragged = [], []
    bar.tab_rename_requested.connect(renamed.append)
    bar.tab_detach_requested.connect(lambda idx, pos: dragged.append(idx))
    point = bar.tabRect(1).center()
    QTest.mouseDClick(bar, Qt.MouseButton.LeftButton, pos=point)
    assert renamed == [1]
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseMove(bar, point + QPoint(QApplication.startDragDistance() + 2, 0))
    assert dragged == [1]
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=point + QPoint(0, 60))
    assert tabs.currentIndex() == 0
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=point)
    assert tabs.currentIndex() == 1
