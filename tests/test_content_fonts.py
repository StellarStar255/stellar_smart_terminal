import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QEvent, QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication
from content_fonts import default_editor_font
from font_dialog import ContentFontDialog
from main_window import MainWindow
import app_config


_app = None


def test_content_font_preview_and_window_lifecycle(tmp_path, monkeypatch):
    global _app
    _app = QApplication.instance() or QApplication([])
    app = _app
    monkeypatch.setattr(app_config, "get_config_path", lambda: tmp_path / "config.json")
    windows = [MainWindow(), MainWindow()]
    first, peer = windows
    old_font = app.font()
    previous = app_config.read_config()
    dialog = ContentFontDialog(first)
    try:
        if dialog.terminal.count() < 2:
            pytest.skip("Qt has no installed monospace font")
        first.show()
        dialog.show()
        app.processEvents()
        index = dialog.terminal.findData("Menlo")
        dialog.terminal.setCurrentIndex(max(1, index))
        family = dialog.terminal.currentData()
        dialog.editor.setCurrentIndex(dialog.editor.findData(family))
        assert dialog.preview.term_font.families() == [family]
        assert dialog.preview._backend is None
        assert dialog.preview.screen.buffer[2][2].data == "中"
        assert dialog.preview.screen.buffer[2][4].data == "文"
        point = QPoint(dialog.preview._col_tile(4)[0], dialog.preview._row_tile(2)[0])
        assert dialog.preview._pos_to_cell(point) == (2, 4)
        assert not dialog.preview.grab().isNull()
        for height in (dialog.height(), dialog.height() + 120):
            dialog.resize(dialog.width(), height)
            app.processEvents()
            code = dialog._code_sample
            assert code.y() == dialog.preview.y() == dialog._panes.contentsMargins().top()
            assert code.contentsRect().top() == dialog.preview.PADDING
            assert code.alignment() & Qt.AlignmentFlag.AlignTop
        dialog.reject()
        assert app_config.read_config().get("terminal_font_family") == previous.get("terminal_font_family")
        ui_family = dialog.interface.itemData(max(1, dialog.interface.findData("Helvetica")))
        dialog.interface.setCurrentIndex(dialog.interface.findData(ui_family))
        assert first._save_content_fonts(*dialog.families())
        app.processEvents()
        windows.append(MainWindow())
        for window in windows:
            assert window._gui_font_family == ui_family
            assert window.gui_font_spin.font().families()[0] == ui_family
            assert window._view_menu.font().families()[0] == ui_family
            window._ensure_explorer_panel()
            assert window.explorer_panel.tree_view.font().families()[0] == ui_family
            assert window._terminal_font_family == family
            for terms in window.tab_terminals.values():
                assert all(term.term_font.families() == [family] for term in terms)
            pane = window.editor_area.active_pane
            assert pane.editor.font().families() == [family]
            assert pane.editor.tabStopDistance() == 4 * pane.editor.fontMetrics().horizontalAdvance(" ")
        peer.editor_area.split_pane(peer.editor_area.active_pane, Qt.Orientation.Horizontal)
        assert peer.editor_area.active_pane.editor.font().families() == [family]
        tab = peer._add_new_tab()
        assert peer.tab_terminals[tab][0].term_font.families() == [family]
        assert first._save_content_fonts("", family, ui_family)
        term = peer.tab_terminals[tab][0]
        assert term.term_font.families() == term._default_term_font.families()
        assert peer.editor_area.active_pane.editor.font().families() == [family]
        term.apply_font_family("Missing Grid Font For Test")
        assert term.term_font.families() == term._default_term_font.families()
        assert first._save_content_fonts("", "", "")
        assert peer.gui_font_spin.font().families()[0] != ui_family
        assert peer.editor_area.active_pane.editor.font().families() == default_editor_font().families()
    finally:
        dialog.preview.cleanup()
        dialog.close()
        dialog.deleteLater()
        for window in windows:
            window._force_closing = True
            window.close()
            window.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        app.setFont(old_font)


def test_preview_fits_after_resizing_and_shares_interface_font(tmp_path, monkeypatch):
    from PyQt6.QtGui import QFontInfo
    from PyQt6.QtWidgets import QBoxLayout, QLabel

    global _app
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(app_config, "get_config_path", lambda: tmp_path / "config.json")
    window = MainWindow()
    window._global_zoom_delta = 20
    window._gui_font_size = 24
    dialog = ContentFontDialog(window)
    try:
        dialog.show()
        filename = next(label for label in dialog.findChildren(QLabel) if label.text() == "main.py")
        menus = dialog.findChild(QLabel, "menuFontSample")
        code = dialog._code_sample
        dialog.interface.showPopup()
        _app.processEvents()
        view = dialog.interface.view()
        if dialog.interface.count() > 14:
            assert view.verticalScrollBar().maximum() > 0
            last = view.model().index(dialog.interface.count() - 1, 0)
            view.scrollTo(last)
            assert view.viewport().rect().contains(view.visualRect(last).center())
        dialog.interface.hidePopup()
        header = menus.parentWidget()

        def preview_inset_matches():
            stacked = dialog._panes.direction() == QBoxLayout.Direction.TopToBottom
            frame_left = dialog.preview.x() if stacked else dialog._pane_rule.geometry().right() + 1
            return code.x() + code.contentsRect().left() == frame_left + dialog.preview.PADDING

        # The platform may clamp the dialog to its available desktop. Verify
        # the visible samples and their insets in whichever layout fits.
        for width in (1600, 480, 1600, 480):
            dialog.resize(width, dialog.height())
            dialog.interface.setCurrentIndex(min(1, dialog.interface.count() - 1))
            for _ in range(100):
                _app.processEvents()
                if (not dialog._preview_layout_timer.isActive() and preview_inset_matches()
                        and not code.geometry().intersects(dialog.preview.geometry())):
                    break
                QTest.qWait(10)
            assert not dialog._preview_layout_timer.isActive()
            assert header.height() == header.sizeHint().height()
            assert header.y() <= 2
            assert QFontInfo(filename.font()).family() == QFontInfo(menus.font()).family()
            assert filename.font().pointSize() == menus.font().pointSize() == 24
            assert code.width() + 1 >= code.sizeHint().width()
            assert code.height() >= code.sizeHint().height()
            assert dialog.preview.width() >= 16 * dialog.preview.char_width + 2 * dialog.preview.PADDING
            assert not code.geometry().intersects(dialog.preview.geometry())
            assert preview_inset_matches()
    finally:
        dialog.preview.cleanup()
        dialog.close()
        window._force_closing = True
        window.close()
        window.deleteLater()
        _app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
