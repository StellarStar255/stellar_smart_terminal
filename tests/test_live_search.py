from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtWidgets import QApplication
from PyQt6.QtTest import QTest

from live_search import LiveSearch
from main_window import MainWindow


def test_open_terminal_search_across_windows_and_closed_target():
    global app
    app = QApplication.instance() or QApplication([])
    a, b = MainWindow(), MainWindow()
    try:
        a.show()
        b.show()
        app.processEvents()
        idx = b._add_new_tab(tab_name='Orchard')
        term = b.terminal
        term._on_output(('蓝莓 orchard-24\r\n' + 'more\r\n' * 120).encode())
        b.tab_widget.setCurrentIndex(0)
        dialog = LiveSearch(a)
        dialog.show()
        dialog.scope.setCurrentIndex(1)
        dialog.query.setText('orchard-24')
        QTest.qWait(350)
        assert not dialog.results.count()
        dialog.scope.setCurrentIndex(0)
        dialog.query.setText('unrelated')
        dialog.query.setText('ORCHARD-24')
        for _ in range(100):
            QTest.qWait(20)
            if dialog.results.count():
                break
        assert dialog.results.count() == 1
        assert '蓝莓' in dialog.results.item(0).text()
        assert 'more' in dialog.preview.toPlainText()
        assert dialog.preview.extraSelections()[0].cursor.selectedText() == 'orchard-24'
        QTest.keyClick(dialog.query, Qt.Key.Key_Return)
        assert b.tab_widget.currentIndex() == idx
        assert b.active_terminal is term
        for _ in range(100):
            if term._search_matches:
                break
            QTest.qWait(10)
        assert term._search_matches[0][1:] == (5, 10)
        assert term.scroll_offset > 0
        dialog = LiveSearch(a)
        dialog.show()
        dialog.query.setText('orchard-24')
        for _ in range(100):
            QTest.qWait(20)
            if dialog.results.count():
                break
        assert dialog.results.count() == 1
        b._close_tab(idx)
        dialog.jump()
        assert dialog.results.count() == 0
        dialog.reject()
    finally:
        for w in (a, b):
            w._force_closing = True
            w.close()
            w.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
