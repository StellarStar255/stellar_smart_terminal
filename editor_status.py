"""Editor position and statistics, with optional auto-hide for the focus reader."""
from bisect import bisect_right
from math import ceil
import re

from PyQt6.QtCore import Qt, QTimer, QEvent
from PyQt6.QtGui import QTextCursor
from PyQt6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QPushButton, QSizePolicy,
                             QInputDialog)
from message_box import MessageBox as QMessageBox
from i18n import t
import markdown_source


_HAN = re.compile(r'[\u3400-\u9fff\U00020000-\U000323af]')
_WORD = re.compile(r"[a-zA-Z]+(?:['’-][a-zA-Z]+)*")


def _counts(text):
    return len(_HAN.findall(text)), len(_WORD.findall(text))


def statistics(text, markdown):
    han, words = _counts(text)
    chars = sum(not c.isspace() for c in text)
    total = done = 0
    read_han, read_words = han, words
    if markdown:
        lines = text.split('\n')
        spans = {}
        for link in markdown_source.links(lines):
            line = lines[link.line]
            # Keep the visible label, never the destination, reference key or title.
            label_end = line.find(']', link.start, link.end)
            start = link.start if line[link.start] == '<' else label_end + 1
            if start >= link.start:
                spans.setdefault(link.line, []).append((start, link.end))
        read_han = read_words = 0
        for n, line in markdown_source.content_lines(lines):
            task = markdown_source.TASK.match(line)
            if task:
                total += 1
                done += task[1] != ' '
            if re.match(r'^ {0,3}\[[^\]]+\]:', line):
                continue
            if n in spans:
                pieces = []
                pos = 0
                for start, end in sorted(spans[n]):
                    if start >= pos:
                        pieces.append(line[pos:start])
                    pos = max(end, pos)
                line = ' '.join([*pieces, line[pos:]])
            line = re.sub(r'(\x60+).*?\1|https?://\S+|\[[xX ]\](?=\s)', '', line)
            h, w = _counts(line)
            read_han += h
            read_words += w
    return han, words, chars, ceil((read_han + 2 * read_words) / 400), done, total


class EditorStatus(QFrame):
    def __init__(self, pane):
        super().__init__(pane)
        self.pane = pane
        self.editor = pane.editor
        self.indexed = None
        self.headings = []
        self.lines = []
        row = QHBoxLayout(self)
        row.setContentsMargins(4, 0, 4, 0)
        row.setSpacing(0)
        self.setFixedHeight(24)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        def button(slot, stretch=0):
            widget = QPushButton()
            widget.setFlat(True)
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            widget.setCursor(Qt.CursorShape.PointingHandCursor)
            widget.clicked.connect(slot)
            row.addWidget(widget, stretch)
            return widget

        self.chapter = button(pane._show_outline, 1)
        self.chapter.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.position = button(self.jump)
        self.encoding = button(self.copy_info)
        self.eol = button(self.copy_info)
        self.stats = button(self.show_stats)
        self.stats.setText('∑')
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.index)
        self.editor.cursorPositionChanged.connect(self.update_cursor)
        self.editor.textChanged.connect(self.schedule)
        self.editor.selectionChanged.connect(self.update_cursor)
        pane._stack.currentChanged.connect(self.refresh)
        self.hide()

    def refresh(self):
        p = self.pane
        self.setVisible(bool(p._current_file and not p._in_image_mode and p._stack.currentIndex() == 0))
        self.encoding.setText(p._file_encoding.upper())
        mixed = p._mixed_endings
        self.eol.setText('LF/CRLF' if mixed else ('CRLF' if p._file_eol == '\r\n' else 'LF'))
        for btn, key in [(self.position, 'jump_line'), (self.stats, 'stats'),
                         (self.chapter, 'outline'), (self.encoding, 'copy_info'), (self.eol, 'copy_info')]:
            btn.setToolTip(t('editor.' + key))
            btn.setAccessibleName(btn.toolTip())
        doc = self.editor.document()
        if getattr(self, 'watched', None) is not doc:
            self.watched = doc
            try:
                doc.contentsChange.connect(self.changed, Qt.ConnectionType.UniqueConnection)
            except TypeError:  # Returning to a document kept by another tab.
                pass
        self.indexed = None
        self.schedule()
        self.update_cursor()

    def changed(self, pos, removed, added):
        doc = self.editor.document()
        if self.sender() is not doc or self.indexed is not doc:
            return
        block = doc.findBlock(pos)
        n = block.blockNumber()
        if (doc.blockCount() != len(self.snapshot) or not block.isValid()
                or pos + added > block.position() + block.length()):
            self.indexed = None
            return
        before, after = self.snapshot[n], block.text()
        # Rebuild when fence state or Setext interpretation can propagate.
        if (markdown_source.is_fence(before) or markdown_source.is_fence(after)
                or any(re.fullmatch(r' {0,3}(=+|-+)\s*', line)
                       for line in (before, after, *self.snapshot[n+1:n+2]))):
            self.indexed = None
            return
        self.snapshot[n] = after
        if not self.prose[n]:
            return
        i = bisect_right(self.lines, n)
        start = i - 1 if i and self.lines[i-1] == n else i
        item = next(markdown_source.source_headings([after]), None)
        self.headings[start:i] = [(n, *item[1:])] if item else []
        self.lines[start:i] = [n] if item else []

    def schedule(self):
        if not self.isHidden() and self.pane._md_preview_supported:
            if self.indexed is self.editor.document():
                self.update_cursor()
            else:
                self.timer.start(350)
        else:
            self.timer.stop()
            self.indexed = None
            self.snapshot = []
            self.prose = bytearray()
            self.headings = []
            self.lines = []

    def index(self):
        self.timer.stop()
        self.snapshot = self.editor.toPlainText().split('\n')
        self.prose = bytearray(len(self.snapshot))
        for n, _ in markdown_source.prose(self.snapshot):
            self.prose[n] = 1
        self.headings = list(markdown_source.source_headings(self.snapshot))
        self.indexed = self.editor.document()
        self.lines = [h[0] for h in self.headings]
        self.update_cursor()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.encoding.setVisible(self.width() >= 275)
        self.eol.setVisible(self.width() >= 210)
        self.update_cursor()

    def update_cursor(self):
        if self.isHidden():
            return
        cur = self.editor.textCursor()
        row = cur.blockNumber()
        cur.movePosition(QTextCursor.MoveOperation.StartOfBlock, QTextCursor.MoveMode.KeepAnchor)
        position = f'{row + 1} : {len(cur.selectedText()) + 1}'
        selection = self.editor.textCursor()
        if selection.hasSelection():
            text = selection.selectedText()
            lines = text.count('\u2029') + 1
            words = sum(_counts(text))
            summary = f'↕ {lines}  ·  # {len(text)}  ·  W {words}'
            self.position.setToolTip(t('editor.selected_counts', lines=lines, chars=len(text), words=words)
                                     + '  ' + t('editor.jump_line'))
            position = summary if self.width() < 580 else summary + '   ' + position
        else:
            self.position.setToolTip(t('editor.jump_line'))
        self.position.setText(position)
        i = bisect_right(self.lines, row) - 1
        title = self.headings[i][2] if i >= 0 else ''
        self.chapter.setEnabled(self.pane._md_preview_supported)
        self.chapter.setToolTip(title or t('editor.outline'))
        short = self.chapter.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight,
                                                      max(0, self.chapter.width() - 16))
        self.chapter.setText(short.replace('&', '&&'))

    def jump(self):
        line, ok = QInputDialog.getInt(self, t('editor.jump_line'), t('editor.jump_line'),
                                       self.editor.textCursor().blockNumber() + 1, 1, self.editor.blockCount())
        if ok:
            self.pane.goto_line(line)

    def copy_info(self):
        QApplication.clipboard().setText(self.sender().text())

    def show_stats(self):
        han, words, chars, minutes, done, total = statistics(
            self.editor.toPlainText(), self.pane._md_preview_supported)
        lines = [f"{t('editor.' + key)}    {value:,}" for key, value in
                 [('han', han), ('english_words', words), ('chars', chars), ('minutes', minutes)]]
        if total:
            lines.append(f"{t('editor.tasks_done')}    {done}/{total}  ({done/total:.0%})")
        QMessageBox.information(self.pane._focus_dialog or self, t('editor.stats'), '\n'.join(lines))


class ReaderToolbar(QFrame):
    def __init__(self, dialog, viewport):
        super().__init__(dialog)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.collapse)
        self.auto = False
        for widget in (dialog, viewport):
            widget.setMouseTracking(True)
            widget.installEventFilter(self)

    def set_auto(self, enabled):
        self.auto = enabled
        self.show()
        if enabled:
            self.timer.start(2000)
        else:
            self.timer.stop()

    def collapse(self):
        if not self.auto:
            return
        if self.underMouse() or self.isAncestorOf(QApplication.focusWidget()) or QApplication.activePopupWidget():
            self.timer.start(1200)
        else:
            self.hide()

    def eventFilter(self, obj, event):
        if self.auto and event.type() == QEvent.Type.MouseMove and event.position().y() <= 18:
            self.show()
            self.timer.start(2000)
        return False
