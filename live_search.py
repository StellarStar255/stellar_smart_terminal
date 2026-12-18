"""Search retained terminal rows. Only one pane snapshot is in flight."""
import re
import logging
from collections import deque
from threading import Event
from weakref import ref

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QPointF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QTextCharFormat, QTextLayout, QTextDocument
from PyQt6.QtWidgets import (QApplication, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
                             QListWidget, QPlainTextEdit, QStyle, QStyledItemDelegate,
                             QStyleOptionViewItem, QTextEdit, QVBoxLayout)

from i18n import t
from window_navigator import WindowNavigatorPanel


def scan(term, query, cancel, cache=None):
    # Only Python screen data is accessed on the search worker.
    if not term._screen_lock.acquire(timeout=.04):
        return None
    try:
        if cancel.is_set() or term._cleaned_up:
            return []
        cols = term.screen.columns
        history = term._get_history_top()
        anchor = (id(term.screen), term.screen._in_alt_screen, term._search_origin(len(history)))
        screen = [term.screen.buffer[row] for row in range(term.term_rows)]
        flags = [getattr(line, 'soft_wrapped', False) for line in screen]
        visible = [dict(line) for line in screen]
    finally:
        term._screen_lock.release()
    hits = []
    needle = query.lower()
    count = len(history) + len(visible)

    def wrapped(row):
        return (getattr(history[row], 'soft_wrapped', False) if row < len(history)
                else flags[row - len(history)])

    def row_text(row):
        line = history[row] if row < len(history) else visible[row - len(history)]
        if not line:
            return ''
        # Avoid building column maps and scanning blank right margins on misses.
        if isinstance(line, dict) and not wrapped(row) and not needle.endswith(' ') and all(hasattr(c, 'data') for c in line.values()):
            return ''.join(cell.data if cell is not None else ' '
                           for cell in (line.get(i) for i in range(max(line) + 1)))
        return term._extract_search_line(line, cols)[0]

    signature = (anchor[:2], cols, len(visible), query)
    floor = 0
    if cache and cache['signature'] == signature:
        floor = max(0, cache['boundary'] - anchor[2] - 2)
        if floor > len(history):
            floor = 0
        while floor and wrapped(floor - 1):
            floor -= 1

    def reuse_history():
        """Append immutable hits and return the exclusive end of any remaining scan."""
        for hit in cache['hits']:
            r, text, offset, context, center, stamp = hit
            relative = r + stamp[2] - anchor[2]
            if relative < 0:
                # Eviction may split a wrapped line, exposing a later
                # occurrence after its original first match disappeared.
                end = 1
                while end < floor and wrapped(end - 1):
                    end += 1
                if hits and hits[-1][0] + hits[-1][-1][2] - anchor[2] < end:
                    return 0
                return end
            if relative < floor:
                if relative < center:
                    # The match survived, but its preview lost older rows.
                    hit = (r, text, offset, context[center - relative:], relative, stamp)
                hits.append(hit)
                if len(hits) == 100:
                    return 0
        if len(cache['hits']) < 100:
            return 0
        # A capped scan may have skipped older hits. Resume before the
        # oldest cached logical line if screen edits left vacancies.
        oldest = cache['hits'][-1]
        end = min(floor, oldest[0] + oldest[-1][2] - anchor[2])
        while end and wrapped(end - 1):
            end -= 1
        return end

    end = count
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    while end and not cancel.is_set():
        if end == floor:
            end = reuse_history()
            floor = 0
            continue
        row = end - 1
        while row and wrapped(row - 1):
            row -= 1
        line_start = row
        parts = []
        for i in range(row, end):
            if cancel.is_set():
                return []
            parts.append(row_text(i))
        text = ''.join(parts)
        found = pattern.search(text)
        if found:
            # Keep the physical rows containing this hit. Revalidating a
            # megabyte-long wrapped line on the UI thread blocks input.
            offset = found.start()
            first = 0
            while first < len(parts) and offset >= len(parts[first]):
                offset -= len(parts[first])
                first += 1
            last = first + 1
            length = len(parts[first])
            while length < offset + len(query):
                length += len(parts[last])
                last += 1
            text = ''.join(parts[first:last])
            end = row + last
            row += first
            start = max(0, row - 2)
            context = [row_text(i).rstrip() for i in range(start, row)]
            context.append(text.rstrip())
            context.extend(row_text(i).rstrip() for i in range(end, min(count, end + 2)))
            hits.append((row, text, offset, context, row - start, (*anchor, last - first)))
            if len(hits) >= 100:
                break
        end = line_start
    if cache is not None and not cancel.is_set():
        cache.update(signature=signature, boundary=anchor[2] + len(history), hits=hits)
    return hits


def locate(term, row, text, query, anchor=None):
    # A rolling buffer may have evicted the original row. Never select an
    # unrelated match merely because it now occupies the same coordinates.
    if not term._screen_lock.acquire(blocking=False):
        return None
    try:
        history = term._get_history_top()
        stop = len(history) + term.term_rows
        if anchor:
            screen_id, alternate, origin, count = anchor
            if id(term.screen) != screen_id or term.screen._in_alt_screen != alternate:
                return None
            row -= term._search_origin(len(history)) - origin
            stop = min(stop, row + count)
        if row < 0 or row >= len(history) + term.term_rows:
            return None
        lines = []
        for i in range(row, stop):
            line = history[i] if i < len(history) else term.screen.buffer[i - len(history)]
            wrapped = getattr(line, 'soft_wrapped', False)
            lines.append((*term._extract_search_line(line, term.screen.columns), wrapped))
            if not wrapped:
                break
        if ''.join(part[0] for part in lines).rstrip() != text.rstrip():
            return None
        return term._match_search_snapshot(query, [], lines, term.screen.columns,
                                           lambda: False, first_row=row) or None
    finally:
        term._screen_lock.release()


def highlight():
    fmt = QTextCharFormat()
    fmt.setBackground(QColor('#ffda74'))
    fmt.setForeground(QColor('#272119'))
    return fmt


class HitDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style()
        rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, opt.widget)
        text = opt.text
        opt.text = ''
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        painter.save()
        painter.setClipRect(rect)
        selected = opt.state & QStyle.StateFlag.State_Selected
        painter.setPen((opt.palette.highlightedText() if selected else opt.palette.text()).color())
        layout = QTextLayout(text, opt.font)
        start, length = index.data(Qt.ItemDataRole.UserRole)
        span = QTextLayout.FormatRange()
        span.start = len(text[:start].encode('utf-16-le')) // 2
        span.length = len(text[start:start + length].encode('utf-16-le')) // 2
        span.format = highlight()
        layout.setFormats([span])
        layout.beginLayout()
        line = layout.createLine()
        line.setLineWidth(100000)
        layout.endLayout()
        layout.draw(painter, QPointF(rect.topLeft()))
        painter.restore()


class LiveSearch(QDialog):
    ready = pyqtSignal(object, object, object, str)


    def __init__(self, owner):
        super().__init__(owner)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(t("live.find"))
        self.resize(740, 440)
        layout = QVBoxLayout(self)
        self.query = QLineEdit()
        self.query.setPlaceholderText(t('live.find'))
        self.query.setClearButtonEnabled(True)
        self.scope = QComboBox()
        self.scope.addItems([t('live.all'), t('live.current')])
        header = QHBoxLayout()
        header.addWidget(self.query, 1)
        header.addWidget(self.scope)
        layout.addLayout(header)
        self.results = QListWidget()
        self.results.setItemDelegate(HitDelegate(self.results))
        self.results.setUniformItemSizes(True)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setMaximumHeight(140)
        self.preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.status = QLabel()
        layout.addWidget(self.results, 1)
        layout.addWidget(self.preview)
        layout.addWidget(self.status)
        self.results.currentRowChanged.connect(self.show_context)
        self.scope.currentIndexChanged.connect(self.restart)
        self.ready.connect(self.receive, Qt.ConnectionType.QueuedConnection)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.advance)
        self.refresh = QTimer(self)
        self.refresh.setSingleShot(True)
        self.refresh.timeout.connect(self.poll_output)
        self.cancel = Event()
        self.query.installEventFilter(self)
        self.query.textChanged.connect(self.restart)
        self.query.returnPressed.connect(self.jump)
        self.results.itemActivated.connect(self.jump)
        self.results.itemClicked.connect(self.jump)
        self.finished.connect(self.stop)

    def show_context(self, index):
        self.preview.setExtraSelections([])
        self.preview.clear()
        if index < 0:
            return
        _, _, _, lines, center, _ = self.hits[index]
        self.preview.setPlainText('\n'.join(lines))
        doc = self.preview.document()
        block = doc.findBlockByNumber(center)
        cursor = doc.find(self.query.text(), block.position(), QTextDocument.FindFlag(0))
        if not cursor.isNull():
            selection = QTextEdit.ExtraSelection()
            selection.cursor = cursor
            selection.format = highlight()
            cursor.clearSelection()
            self.preview.setTextCursor(cursor)
            self.preview.setExtraSelections([selection])

    def eventFilter(self, obj, event):
        if (obj is self.query and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self.results.count()):
            step = 1 if event.key() == Qt.Key.Key_Down else -1
            self.results.setCurrentRow((self.results.currentRow() + step) % self.results.count())
            return True
        return super().eventFilter(obj, event)

    def stop(self):
        self.timer.stop()
        self.refresh.stop()
        self.cancel.set()

    def restart(self):
        self.stop()
        self.cancel = Event()
        self.sources = {}
        self.cache = {}
        self.results.clear()
        self.hits = []
        self.pending = deque()
        self.status.clear()
        if self.query.text():
            self.status.setText('…')
            windows = [self.parent()]
            if not self.scope.currentIndex():
                windows.extend(w for w in QApplication.topLevelWidgets() if w is not self.parent())
            for w in windows:
                if not isinstance(w, type(self.parent())) or not w.isVisible():
                    continue
                for idx, group in w.tab_terminals.items():
                    for i, term in enumerate(group, 1):
                        pane = term.get_split_label() or i
                        label = f"{w.windowTitle()}  ›  {w.tab_widget.tabText(idx)}  ›  {pane}"
                        target = ref(term)
                        self.sources[target] = (label, None)
                        self.cache[target] = {}
                        self.pending.append((target, label))
            self.timer.start(110)

    def poll_output(self):
        for target, (label, revision) in list(self.sources.items()):
            term = target()
            if term is None or sip.isdeleted(term) or term._cleaned_up:
                del self.sources[target], self.cache[target]
                self.replace_rows(target, label, [])
            elif term._output_revision != revision:
                self.pending.append((target, label))
        self.advance()

    def advance(self):
        while self.pending:
            target, label = self.pending.popleft()
            term = target()
            if term is None or sip.isdeleted(term) or term._cleaned_up:
                continue
            self.sources[target] = (label, term._output_revision)
            term._get_search_executor().submit(self.worker, term, self.query.text(), self.cancel,
                                               target, label, self.cache[target])
            break
        else:
            self.status.setText(f"{t('live.lines')}  {len(self.hits)}")

            if self.sources:
                self.refresh.start(650)

    def worker(self, term, query, cancel, target, label, cache):
        try:
            rows = scan(term, query, cancel, cache)
        except Exception:
            logging.getLogger(__name__).exception("Open terminal search failed")
            rows = []
        if not cancel.is_set():
            try:
                self.ready.emit(cancel, rows, target, label)
            except RuntimeError:
                pass  # Owner window closed during scan.

    def receive(self, cancel, rows, target, label):
        if cancel is not self.cancel or cancel.is_set():
            return
        if rows is None:
            self.pending.append((target, label))
        else:
            self.replace_rows(target, label, rows)
        self.status.setText(f"{t('live.lines')}  {len(self.hits)} …")
        self.advance()

    def replace_rows(self, target, label, rows):
        def identity(hit):
            source, row, _, _, _, anchor = hit
            return source, anchor[:2], row + anchor[2]

        indices = [i for i, hit in enumerate(self.hits) if hit[0] is target]
        # Most output does not touch a hit. Avoid rebuilding list items or
        # resetting a selected preview while the user is reading it.
        if len(rows) == len(indices) and all(
            self.hits[i][1:] == (row, text, context, center, anchor)
            for i, (row, text, _, context, center, anchor) in zip(indices, rows)
        ):
            return
        index = self.results.currentRow()
        selected = identity(self.hits[index]) if index >= 0 else None
        scrollbar = self.results.verticalScrollBar()
        position = scrollbar.value()
        at = indices[0] if indices else len(self.hits)
        self.results.blockSignals(True)
        try:
            for i in reversed(indices):
                self.results.takeItem(i)
                del self.hits[i]
            prefix = self.fontMetrics().elidedText(label, Qt.TextElideMode.ElideMiddle,
                                                    self.results.width() // 3) + '    '
            for i, (row, text, offset, context, center, anchor) in enumerate(rows, at):
                self.hits.insert(i, (target, row, text, context, center, anchor))
                start = max(0, offset - 24)
                snippet = text[start:offset + 100].rstrip()
                self.results.insertItem(i, prefix + snippet)
                item = self.results.item(i)
                item.setData(Qt.ItemDataRole.UserRole, (len(prefix) + offset - start, len(self.query.text())))
                item.setToolTip(label)
            current = next((i for i, h in enumerate(self.hits) if identity(h) == selected),
                           min(max(0, index), len(self.hits) - 1))
            self.results.setCurrentRow(current)
            scrollbar.setValue(position + current - index if index >= 0 else 0)
        finally:
            self.results.blockSignals(False)
        if index < 0 or current < 0 or selected[0] is target:
            self.show_context(current)

    def jump(self):
        index = self.results.currentRow()
        if index < 0 or self.cancel.is_set():
            return
        target, row, text, _, _, anchor = self.hits[index]
        term = target()
        query = self.query.text()
        if term is not None and not sip.isdeleted(term) and not term._cleaned_up:
            win = term.window()
            tab = win._find_tab_of_terminal(term) if isinstance(win, type(self.parent())) else None
            matches = locate(term, row, text, query, anchor) if tab is not None else None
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
                term._search_base = term._search_origin(term._get_history_count())
                term._on_search_finished(term._search_seq, matches)
                # Rebuild the pane's full next/previous list around this hit.
                term._search_anchor = matches[0]
                term._perform_search()
                return
        self.restart()
        self.status.setText(t('live.stale'))
