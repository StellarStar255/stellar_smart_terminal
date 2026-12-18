from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtWidgets import QApplication, QLineEdit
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


def test_wrapped_search_respects_explicit_breaks():
    global app
    import threading
    from terminal_widget import TerminalWidget
    from live_search import scan, locate
    app = QApplication.instance() or QApplication([])
    term = TerminalWidget()
    try:
        term.show()
        QTest.qWait(50)
        width = term.screen.columns
        term.stream.feed('x' * (width - 4) + 'pear果园\r\npear\r\n果园\r\n')
        rows = scan(term, 'pear果园', threading.Event())
        assert len(rows) == 1
        hits = locate(term, rows[0][0], rows[0][1], 'pear果园')
        assert hits[0].spans == [(0, width - 4, 4), (1, 0, 4)]
        term._show_search_bar()
        term._search_bar.findChild(QLineEdit).setText('PEAR果园')
        for _ in range(100):
            QTest.qWait(10)
            if term._search_matches:
                break
        assert len(term._search_matches) == 1
        assert term._search_matches[0].spans == hits[0].spans
        assert not term.grab().isNull()
        term._hide_search_bar()
        term.stream.feed('next\r\n' * (term.term_rows + 4))
        hits = term._match_search_snapshot('PEAR果园', term._get_history_top(), [], width, lambda: False)
        assert len(hits) == 1 and hits[0].spans[1] == (1, 0, 4)
    finally:
        term.cleanup()
        term.deleteLater()


def test_rolling_history_tracks_original_and_rejects_evicted_duplicate():
    import threading
    from collections import deque
    from terminal_widget import TerminalWidget
    from live_search import scan, locate
    global app
    app = QApplication.instance() or QApplication([])
    term = TerminalWidget()
    try:
        term.screen.history = term.screen.history._replace(top=deque(maxlen=10))
        term.stream.feed('a\r\n' * 6 + 'melon\r\n' + 'b\r\n' * (term.term_rows + 2))
        row, text, _, _, _, anchor = scan(term, 'melon', threading.Event())[0]
        term.stream.feed('c\r\n' * 3)
        matches = locate(term, row, text, 'melon', anchor)
        assert matches[0][0] == row - 3
        term.stream.feed('melon\r\n' * (term.term_rows + 20))
        assert locate(term, row, text, 'melon', anchor) is None
    finally:
        term.cleanup()
        term.deleteLater()


def test_long_line_jump_checks_only_hit_rows(monkeypatch):
    import threading
    from terminal_widget import TerminalWidget
    from live_search import scan, locate
    global app
    app = QApplication.instance() or QApplication([])
    term = TerminalWidget()
    try:
        width = term.screen.columns
        term.stream.feed('x' * (2 * width - 4) + 'pear果园' + 'y' * width)
        term.screen.history.top.extend([term.screen.buffer[0]] * 5000)
        row, text, offset, _, _, anchor = scan(term, 'pear果园', threading.Event())[0]
        calls = []
        extract = term._extract_search_line
        monkeypatch.setattr(term, '_extract_search_line', lambda *args: calls.append(1) or extract(*args))
        hits = locate(term, row, text, 'pear果园', anchor)
        assert len(calls) == 2 and offset == width - 4
        assert hits[0].spans == [(row, width - 4, 4), (row + 1, 0, 4)]
    finally:
        term.cleanup()
        term.deleteLater()


def test_output_refresh_preserves_selected_hit_and_scrollback(monkeypatch):
    from terminal_widget import TerminalWidget
    global app
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(TerminalWidget, 'start_process', lambda *a, **kw: None)
    win = MainWindow()
    win.show()
    QTest.qWait(80)
    term = win.terminal
    dialog = LiveSearch(win)

    def wait_for(condition):
        for _ in range(150):
            QTest.qWait(20)
            if condition():
                return
        raise AssertionError('search refresh timed out')

    try:
        term._on_output(b'pear old\r\n' + b'line\r\n' * 120 + b'pear later\r\n')
        term._show_search_bar()
        term._search_bar.findChild(QLineEdit).setText('pear')
        dialog.show()
        dialog.query.setText('pear')
        wait_for(lambda: len(term._search_matches) == dialog.results.count() == 2)
        dialog.results.setCurrentRow(1)
        term._current_match_index = 0
        term._scroll_to_match()
        before = term._get_history_count() - term.scroll_offset
        term._on_output(b'pear newest')
        wait_for(lambda: len(term._search_matches) == dialog.results.count() == 3)
        assert 'pear old' in dialog.results.currentItem().text()
        assert term._current_match_index == 0
        assert term._get_history_count() - term.scroll_offset == before
        term._on_output(b'\rplum newest\r\n')
        wait_for(lambda: len(term._search_matches) == dialog.results.count() == 2)
        assert 'pear old' in dialog.results.currentItem().text()
        term._hide_search_bar()
        dialog.reject()
        term._on_output(b'pear hidden\r\n')
        QTest.qWait(650)
        assert not term._search_matches
    finally:
        win._force_closing = True
        win.close()
        win.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_incremental_results_match_full_scan_after_eviction():
    from collections import deque
    from threading import Event
    from terminal_widget import TerminalWidget
    from live_search import scan
    global app
    app = QApplication.instance() or QApplication([])
    term = TerminalWidget()
    cache = {}
    try:
        term.screen.history = term.screen.history._replace(top=deque(maxlen=24))
        term.stream.feed('pear old\r\n' + 'line\r\n' * (term.term_rows + 8))
        for batch in ('pear now', '\r\n' * 4, 'pear next\r\n' * 7, 'line\r\n' * 50):
            term.stream.feed(batch)

            def positions(rows):
                return [(row + anchor[2], text, offset) for row, text, offset, _, _, anchor in rows]

            assert positions(scan(term, 'pear', Event(), cache)) == positions(scan(term, 'pear', Event()))
    finally:
        term.cleanup()
        term.deleteLater()


def test_clear_and_reflow_refresh_both_searches_without_output(monkeypatch):
    from terminal_widget import TerminalWidget
    global app
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(TerminalWidget, 'start_process', lambda *a, **kw: None)
    win = MainWindow()
    win.show()
    QTest.qWait(80)
    term = win.terminal
    dialog = LiveSearch(win)

    def wait_for_count(count):
        for _ in range(200):
            QTest.qWait(20)
            if len(term._search_matches) == dialog.results.count() == count:
                return
        raise AssertionError((term._search_matches, dialog.results.count(), count))

    try:
        term._on_output(b'pear old\r\n' + b'row\r\n' * 125 + b'pear new')
        term._show_search_bar()
        term._search_bar.findChild(QLineEdit).setText('pear')
        dialog.show()
        dialog.query.setText('pear')
        wait_for_count(2)
        old_seq = term._search_seq
        old_matches = list(term._search_matches)
        term.clear_scrollback()
        term._on_search_finished(old_seq, old_matches)
        assert not term._search_matches
        wait_for_count(1)
        assert 'pear new' in dialog.results.item(0).text()
        assert term._search_matches[0][0] == term.screen.cursor.y
        win.resize(win.width() + 95, win.height())
        QTest.qWait(400)
        wait_for_count(1)
        assert term._search_matches[0][0] == term.screen.cursor.y
        term.clear_screen()
        wait_for_count(0)
        assert term._match_label.text() == '0/0'
    finally:
        dialog.reject()
        win._force_closing = True
        win.close()
        win.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_cached_search_refills_after_clear_and_rechecks_split_line(monkeypatch):
    from threading import Event
    from terminal_widget import TerminalWidget
    from live_search import scan
    global app
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(TerminalWidget, 'SCROLLBACK_LINES', 150)
    term = TerminalWidget()
    cache = {}

    def results(state):
        return [(r + stamp[2], text, offset, preview, center, stamp[3])
                for r, text, offset, preview, center, stamp in scan(term, 'pear', Event(), state)]

    try:
        term.stream.feed('pear\r\n' * (150 + term.term_rows))
        assert len(results(cache)) == 100
        term.stream.feed('\x1b[2J')
        assert results(cache) == results(None)
        assert len(cache['hits']) == 100

        term.clear_screen()
        cache.clear()
        term.stream.feed('pear'.ljust(term.screen.columns, 'x') + 'pear\r\n')
        term.stream.feed('plum\r\n' * (150 + term.term_rows - 3))
        assert len(results(cache)) == 1
        term.stream.feed('plum\r\n')
        assert results(cache) == results(None)
        assert len(cache['hits']) == 1
    finally:
        term.cleanup()
        term.deleteLater()
