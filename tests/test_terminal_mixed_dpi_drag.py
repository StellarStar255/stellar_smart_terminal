"""Drag across differently scaled Qt screens in an isolated application."""
import json
import os
from pathlib import Path
import subprocess
import sys


def test_mixed_dpi_drag(tmp_path):
    _run_screens(tmp_path, "selection", [
        {"name": "left", "x": 0, "y": 0, "width": 1200, "height": 800, "logicalDpi": 96},
        {"name": "right", "x": 1200, "y": 0, "width": 1920, "height": 1080, "logicalDpi": 192},
    ])


def test_detached_window_round_trip(tmp_path):
    _run_screens(tmp_path, "detach", [
        {"name": "desk", "x": 0, "y": 0, "width": 1700, "height": 1060, "logicalDpi": 96},
        # The offscreen config uses native pixels. End at x=0 before Qt
        # applies the 2x scale so the two physical displays don't overlap.
        {"name": "left", "x": -3100, "y": 0, "width": 3100, "height": 2100, "logicalDpi": 192},
    ])


def _run_screens(tmp_path, case, screens):
    config = tmp_path / "screens.json"
    config.write_text(json.dumps({"screens": screens}))
    factors = ";".join(f"{s['name']}={i}" for i, s in enumerate(screens, 1))
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root), STELLAR_DATA_DIR=str(tmp_path),
               QT_SCREEN_SCALE_FACTORS=factors, QT_SCALE_FACTOR="1")
    # Pass a relative config path: Qt uses ':' to separate plugin parameters,
    # and an absolute Windows drive path contains a colon.
    env["QT_QPA_PLATFORM"] = f"offscreen:configfile={config.name}"
    subprocess.run([sys.executable, str(Path(__file__).resolve()), case], cwd=tmp_path,
                   env=env, check=True, timeout=30)


def check_detach():
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication
    from main_window import MainWindow
    from window_group_move import GroupMoveSession, map_rect_between, move_windows_to_screen

    app = QApplication([])
    desk, left = app.screens()
    source = MainWindow()
    source.showNormal()
    source.setGeometry(50, 50, 1100, 780)
    QTest.qWait(100)
    child = source._detach_tab(source._add_new_tab(tab_name="Orchid"))

    def wait_for_placement():
        # A busy event loop can consume a whole qWait before the DPI
        # correction timer fires. Check the final geometry after it runs.
        for _ in range(100):
            QTest.qWait(10)
            if getattr(child, "_pending_move_geometry", None) is None:
                return
        raise AssertionError((child.geometry(), child._pending_move_geometry))

    try:
        initial = source.geometry()
        assert child.geometry() == initial
        for cancel in (True, False):
            session = GroupMoveSession([child], initial.center())
            session.drag_to(left.geometry().center())
            wait_for_placement()
            assert child.screen() is left
            assert child.size() == initial.size(), (child.geometry(), initial, left.geometry())
            if cancel:
                session.cancel()
            else:
                session.drag_to(initial.center())
                session.finish(initial.center())
            wait_for_placement()
            assert child.screen() is desk
            assert child.geometry() == initial, child.geometry()
        for drag in (False, True, True):
            for target in (left, desk):
                expected = map_rect_between(child.geometry(), child.screen().availableGeometry(),
                                            target.availableGeometry())
                if drag:
                    session = GroupMoveSession([child], child.geometry().center())
                    session.drag_to(target.geometry().center())
                    session.finish(target.geometry().center())
                else:
                    assert move_windows_to_screen([child], target) == 1
                wait_for_placement()
                assert child.screen() is target
                assert child.geometry() == expected, (child.geometry(), expected)
            assert child.geometry() == initial
        for target in (left, left, desk):
            child._move_window_to_drop(target.geometry().center())
            wait_for_placement()
            assert child.screen() is target, (child.geometry(), target.geometry(), child.screen().name())
            assert child.size() == initial.size(), (child.geometry(), initial)
            assert target.availableGeometry().contains(child.geometry()), (target.geometry(), child.geometry())
    finally:
        for window in (child, source):
            window._force_closing = True
            window.close()


def check_drag():
    from PyQt6.QtCore import QEvent, QPointF, Qt
    from PyQt6.QtGui import QMouseEvent
    from PyQt6.QtWidgets import QApplication
    from terminal_widget import TerminalWidget

    app = QApplication([])
    left, right = app.screens()
    widget = TerminalWidget()
    widget.resize(640, 360)
    widget.show()
    app.processEvents()
    widget.flush_resize()
    widget._process_output_text('\x1b[?1049h\x1b[?1000h' +
                                '\r\n'.join(f'row {i:02} 中文' for i in range(10)))
    button = Qt.MouseButton.LeftButton

    def mouse(kind, row, col, changed, held):
        x, _ = widget._col_tile(col)
        y, _ = widget._row_tile(row)
        app.sendEvent(widget, QMouseEvent(kind, QPointF(x + .25, y + .25), changed,
                                          held, Qt.KeyboardModifier.NoModifier))

    try:
        mouse(QEvent.Type.MouseButtonPress, 2, 0, button, button)
        mouse(QEvent.Type.MouseMove, 4, 9, Qt.MouseButton.NoButton, button)
        expected = 'row 02 中文\nrow 03 中文\nrow 04 中文'
        for screen, ratio in ((right, 2), (left, 1), (right, 2)):
            widget.windowHandle().setScreen(screen)
            widget.move(screen.geometry().x() + 20, 20)
            app.processEvents()
            widget.grab()
            assert widget.windowHandle().screen() is screen
            assert widget.devicePixelRatioF() == widget._cache_pixmap.devicePixelRatio() == ratio
            assert widget._is_selecting and widget._get_selected_text() == expected
        mouse(QEvent.Type.MouseButtonRelease, 4, 9, button, Qt.MouseButton.NoButton)
        widget._copy_selection_to_clipboard()
        assert app.clipboard().text() == expected
    finally:
        widget.cleanup()
        widget.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["detach"]:
        check_detach()
    else:
        check_drag()
