"""Search retained terminal rows. Only one pane snapshot is in flight."""
import logging
from collections import deque
from threading import Event
from weakref import ref

from PyQt6 import sip
from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QLineEdit, QListWidget, QVBoxLayout

from i18n import t
from window_navigator import WindowNavigatorPanel


def scan(term, query, cancel):
    # Only Python screen data is accessed on the search worker.
    while not term._screen_lock.acquire(timeout=.05):
        if cancel.is_set() or term._cleaned_up:
            return []
    try:
        if cancel.is_set() or term._cleaned_up:
            return []
        cols = term.screen.columns
        history = term._get_history_top()
        visible = [dict(term.screen.buffer[row]) for row in range(term.term_rows)]
    finally:
        term._screen_lock.release()
    hits = []
    needle = query.lower()
    for row in reversed(range(len(history) + len(visible))):
        if cancel.is_set():
            break
        line = history[row] if row < len(history) else visible[row - len(history)]
        text, _ = term._extract_search_line(line, cols)
        offset = text.lower().find(needle)
        if offset >= 0:
            hits.append((row, text, offset))
            if len(hits) >= 100:
                break
    return hits


def locate(term, row, text, query):
    # A rolling buffer may have evicted the original row. Never select an
    # unrelated match merely because it now occupies the same coordinates.
    if not term._screen_lock.acquire(blocking=False):
        return None
    try:
        history = term._get_history_top()
        if row >= len(history) + term.term_rows:
            return None
        line = history[row] if row < len(history) else term.screen.buffer[row - len(history)]
        current, cols = term._extract_search_line(line, term.screen.columns)
        if current != text:
            return None
        matches = term._match_search_snapshot(query, [], [(current, cols)], term.screen.columns,
                                              lambda: False)
        return [(row, col, width) for _, col, width in matches] or None
    finally:
        term._screen_lock.release()


class LiveSearch(QDialog):
    def __init__(self, owner):
        super().__init__(owner)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(t("live.find"))
        self.resize(740, 440)
        layout = QVBoxLayout(self)
        self.query = QLineEdit()
        self.query.setPlaceholderText(t('live.find'))
        self.query.setClearButtonEnabled(True)
        self.results = QListWidget()
        self.status = QLabel()
        for widget in (self.query, self.results, self.status):
            layout.addWidget(widget)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.advance)
        self.cancel = Event()
        self.query.installEventFilter(self)
        self.query.textChanged.connect(self.restart)
        self.query.returnPressed.connect(self.jump)
        self.results.itemActivated.connect(self.jump)
        self.results.itemClicked.connect(self.jump)
        self.finished.connect(self.stop)

    def eventFilter(self, obj, event):
        if (obj is self.query and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self.results.count()):
            step = 1 if event.key() == Qt.Key.Key_Down else -1
            self.results.setCurrentRow((self.results.currentRow() + step) % self.results.count())
            return True
        return super().eventFilter(obj, event)

    def stop(self):
        self.timer.stop()
        self.cancel.set()

    def restart(self):
        self.cancel.set()
        self.cancel = Event()
        self.timer.stop()
        self.results.clear()
        self.hits = []
        self.pending = deque()
        self.future = None
        self.status.clear()
        if self.query.text():
            self.status.setText('…')
            for w in QApplication.topLevelWidgets():
                if not isinstance(w, type(self.parent())) or not w.isVisible():
                    continue
                for idx, group in w.tab_terminals.items():
                    for i, term in enumerate(group, 1):
                        pane = term.get_split_label() or i
                        label = f"{w.windowTitle()}  ›  {w.tab_widget.tabText(idx)}  ›  {pane}"
                        self.pending.append((ref(term), label))
            self.timer.start(220)

    def advance(self):
        if self.future is not None:
            if not self.future.done():
                self.timer.start(30)
                return
            try:
                rows = self.future.result()
            except Exception:
                logging.getLogger(__name__).exception("Open terminal search failed")
                self.stop()
                self.status.setText(t("live.stale"))
                return
            for row, text, offset in rows:
                self.hits.append((self.target, row, text))
                snippet = text[max(0, offset - 40):offset + 100].strip()
                self.results.addItem(f"{self.label}    {snippet}")
            self.future = None
            if self.results.currentRow() < 0 and self.hits:
                self.results.setCurrentRow(0)
        while self.pending:
            self.target, self.label = self.pending.popleft()
            term = self.target()
            if term is None or sip.isdeleted(term) or term._cleaned_up:
                continue
            self.future = term._get_search_executor().submit(scan, term, self.query.text(), self.cancel)
            self.timer.start(30)
            break
        self.status.setText(f"{t('live.lines')}  {len(self.hits)}" + (' …' if self.future else ''))

    def jump(self):
        index = self.results.currentRow()
        if index < 0 or self.cancel.is_set():
            return
        target, row, text = self.hits[index]
        term = target()
        query = self.query.text()
        if term is not None and not sip.isdeleted(term) and not term._cleaned_up:
            win = term.window()
            tab = win._find_tab_of_terminal(term) if isinstance(win, type(self.parent())) else None
            matches = locate(term, row, text, query) if tab is not None else None
            if matches:
                self.accept()
                win._hide_git_diff()
                win.tab_widget.setCurrentIndex(tab)
                win.active_terminal = term
                WindowNavigatorPanel._activate_window(win)
                term.setFocus()
                term._show_search_bar()
                term._search_bar.findChild(QLineEdit).setText(query)
                term._search_debounce_timer.stop()
                term._search_seq += 1
                term._on_search_finished(term._search_seq, matches)
                # Rebuild the pane's full next/previous list around this hit.
                term._search_anchor = matches[0]
                term._perform_search()
                return
        self.restart()
        self.status.setText(t('live.stale'))
