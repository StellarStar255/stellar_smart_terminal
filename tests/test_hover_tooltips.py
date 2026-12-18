"""Keep standard Qt tooltips off the item that owns the hover."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QPoint, QRect
from PyQt6.QtGui import QHelpEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QListWidget, QMenu, QPushButton, QTabBar, QToolTip, QVBoxLayout, QWidget

from app import HoverToolTipPlacement


_APP = None


@pytest.mark.parametrize("target", ["button", "tab", "list item", "menu item"])
def test_hover_tooltip_clears_its_target(target):
    global _APP
    _APP = QApplication.instance() or QApplication([])
    placement = HoverToolTipPlacement(_APP)
    _APP.installEventFilter(placement)

    host = QWidget()
    host.setWindowTitle("Hover tooltip test")
    host.resize(290, 180)
    host.move(host.screen().availableGeometry().center() - host.rect().center())
    hint = f"Description for this {target}"
    layout = QVBoxLayout(host)
    if target == "button":
        control = QPushButton("Choose folder")
        control.setFixedHeight(50)
        control.setToolTip(hint)
    elif target == "tab":
        control = QTabBar()
        control.setStyleSheet("QTabBar::tab { min-height: 42px; }")
        control.addTab("First tab")
        control.setTabToolTip(0, hint)
    elif target == "list item":
        control = QListWidget()
        control.setStyleSheet("QListWidget::item { min-height: 42px; }")
        control.addItem("First item")
        control.item(0).setToolTip(hint)
    else:
        control = QMenu(host)
        control.setToolTipsVisible(True)
        control.setStyleSheet("QMenu::item { min-height: 42px; }")
        control.addAction("Choose folder").setToolTip(hint)
    if target != "menu item":
        layout.addWidget(control)
    try:
        host.show()
        assert QTest.qWaitForWindowExposed(host)
        if _APP.platformName() == "cocoa":
            host.activateWindow()
            assert QTest.qWaitForWindowActive(host)
        if target == "button":
            receiver, area = control, control.rect()
        elif target == "tab":
            receiver, area = control, control.tabRect(0)
        elif target == "list item":
            receiver, area = control.viewport(), control.visualItemRect(control.item(0))
        else:
            control.popup(host.mapToGlobal(QPoint(10, 10)))
            _APP.processEvents()
            action = control.actions()[0]
            control.setActiveAction(action)
            receiver, area = control, control.actionGeometry(action)
        point = QPoint(area.center().x(), area.top() + 2)
        global_pos = receiver.mapToGlobal(point)
        QApplication.sendEvent(receiver, QHelpEvent(QEvent.Type.ToolTip, point, global_pos))
        for _ in range(100):
            QTest.qWait(10)
            tip = next((widget for widget in _APP.topLevelWidgets()
                        if widget.inherits("QTipLabel") and widget.isVisible()), None)
            if tip is not None and QToolTip.text() == hint:
                break
        assert tip is not None
        assert QToolTip.text() == hint
        assert not tip.frameGeometry().intersects(QRect(receiver.mapToGlobal(area.topLeft()), area.size()))
    finally:
        QToolTip.hideText()
        if target == "menu item":
            control.close()
        host.close()
        _APP.removeEventFilter(placement)
        placement.deleteLater()
