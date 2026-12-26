"""Search retention, incremental snapshots and viewport highlight regressions."""
import gc
import os
import weakref
from unittest.mock import patch

import pytest
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from terminal_scroll import WrappedMatch
from terminal_widget import TerminalWidget


@pytest.fixture
def terminal(monkeypatch):
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(TerminalWidget, 'SCROLLBACK_LINES', 64)
    w = TerminalWidget()
    w.resize(760, 450)
    w.show()
    app.processEvents()
    w.flush_resize()
    yield w
    w.cleanup()
    w.close()
    w.deleteLater()


def search(w, query, refresh=False):
    w._search_pending_text = query
    w._perform_search(refresh=refresh)
    for _ in range(200):
        QTest.qWait(5)
        if w._search_inflight is None:
            return
    pytest.fail('terminal search did not settle')


def test_search_does_not_retain_evicted_rows(terminal):
    w = terminal
    w._show_search_bar()
    w.stream.feed('chapter one\r\n' * (w.term_rows + 64))
    search(w, 'absent')
    old = weakref.ref(w.screen.history.top[0])
    assert len(w._search_line_cache) == 64
    added = 64 + w.term_rows // 2
    w.stream.feed('chapter two\r\n' * added)
    gc.collect()
    assert old() is None
    search(w, 'two', refresh=True)
    assert len(w._search_line_cache) <= w.screen.history.top.maxlen
    assert len(w._search_matches) == added
    w._on_search_text_changed('')
    assert not w._search_line_cache


def test_incremental_snapshot_only_reads_tail_and_boundary(terminal):
    w = terminal
    w.stream.feed('older\r\n' * 120)
    width = w.screen.columns
    w.stream.feed('x' * (width - 2) + 'ab果园\r\n' + 'item\r\n' * (w.term_rows - 2))
    assert w.screen.history.top[-1].soft_wrapped
    search(w, 'ab果园')
    assert len(w._search_matches) == 1
    w.stream.feed('next\r\n')
    with patch.object(w, '_get_history_slice', wraps=w._get_history_slice) as read:
        search(w, 'ab果园', refresh=True)
        assert (62, 64) in [call.args for call in read.call_args_list]
    assert len(w._search_matches) == 1
    origin = w._search_origin(64) - w._search_base
    assert w._search_matches[0].spans == [(62 + origin, width - 2, 2), (63 + origin, 0, 4)]


def test_sparse_columns_and_overlapping_matches(terminal):
    w = terminal
    w.stream.feed('\x1b[1;8HabaBA\x1b[1;2Hz')
    text, cols = w._extract_search_line(w.screen.buffer[0])
    assert text == ' z     abaBA'.ljust(w.screen.columns)
    assert cols == tuple(range(w.screen.columns))
    search(w, 'ABA')
    assert w._search_matches == [(0, 7, 3), (0, 9, 3)]
    w.stream.feed('\x1b[2;1H梨🍏x\u0301')
    text, cols = w._extract_search_line(w.screen.buffer[1])
    assert text.rstrip() == '梨🍏x\u0301'
    assert cols[:5] == (0, 2, 4, 4, 5)


def test_visible_highlights_include_wrapped_hits_from_above(terminal):
    w = terminal
    w.stream.feed('catalog\r\n' * (w.term_rows + 64))
    w._invalidate_render_cache()
    w.scroll_offset = 10
    w.cursor_visible = False
    w.cursor_timer.stop()
    top = w._get_history_count() - w.scroll_offset
    w._search_base = w._search_origin(w._get_history_count())
    visible = [WrappedMatch([(top - 1, 4, 2), (top, 0, 3)]), (top + 1, 0, 2)]
    w._search_matches = [(i, 1, 2) for i in range(top - 1)] + visible + [(top + w.term_rows, 0, 3)]
    w._current_match_index = top - 1
    filtered = w.grab().toImage()
    w._search_matches = visible
    w._current_match_index = 0
    assert w.grab().toImage() == filtered
    w._search_matches = visible[1:]
    assert w.grab().toImage() != filtered


def test_capped_refresh_refills_partial_row_after_eviction(terminal):
    w = terminal
    w._MAX_SEARCH_RESULTS = 7
    w.stream.feed('pear pear\r\n' * (w.term_rows + 64))
    search(w, 'pear')
    # The renderer reads the visible history during a pending paint.
    # Measure the synchronous search snapshot before pumping paint events.
    with patch.object(w, '_get_history_slice', wraps=w._get_history_slice) as read:
        w._perform_search(refresh=True)
        read.assert_not_called()
        assert w._search_inflight is None
    for batch in (1, 3, 15, 43, 2, w.term_rows):
        w.stream.feed('plum\r\n' * batch)
        search(w, 'pear', refresh=True)
        delta = w._search_origin(64) - w._search_base
        actual = [(r - delta, c, size) for r, c, size in w._search_matches]
        search(w, 'pear')
        assert actual == w._search_matches


def test_capped_visible_hits_can_change_before_freezing(terminal):
    w = terminal
    w._MAX_SEARCH_RESULTS = 3
    w.stream.feed('pear pear pear')
    search(w, 'pear')
    w.stream.feed('\r\x1b[2Kplum' + '\r\n' * w.term_rows)
    search(w, 'pear', refresh=True)
    assert not w._search_matches


def test_capped_refresh_revalidates_distant_jump_target(terminal):
    w = terminal
    w._MAX_SEARCH_RESULTS = 5
    w.stream.feed('pear pear\r\n' * (w.term_rows + 5))
    target = (w.term_rows + 4, 0, 4)
    w._search_anchor = target
    search(w, 'pear')
    assert w._search_matches[w._current_match_index] == target
    w.stream.feed('plum\r\n')
    search(w, 'pear', refresh=True)
    assert len(w._search_matches) == 5
    assert w._search_matches[w._current_match_index] == target
    w.stream.feed('\x1b[2J')
    search(w, 'pear', refresh=True)
    assert target not in w._search_matches
    assert len(w._search_matches) == 5
