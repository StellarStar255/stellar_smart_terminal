"""Editor position and statistics, with optional auto-hide for the focus reader."""
from bisect import bisect_right
from math import ceil
import re

from PyQt6.QtCore import Qt, QTimer, QEvent
from PyQt6.QtGui import QTextCursor
from PyQt6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QPushButton, QSizePolicy,
                             QInputDialog, QMessageBox)
from i18n import t
import markdown_source


def statistics(text, markdown):
    han = len(re.findall(r'[\u3400-\u9fff\U00020000-\U000323af]', text))
    words = len(re.findall(r"[a-zA-Z]+(?:['’-][a-zA-Z]+)*", text))
    chars = sum(not c.isspace() for c in text)
    total = done = 0
    if markdown:
        for _, line in markdown_source.content_lines(text.split('\n')):
            task = markdown_source.TASK.match(line)
            if task:
                total += 1
                done += task[1] != ' '
    return han, words, chars, ceil(han / 400 + words / 200), done, total


class EditorStatus(QFrame):
    def __init__(self, pane):
        super().__init__(pane)
        self.pane = pane
        self.editor = pane.editor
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
        pane._stack.currentChanged.connect(self.refresh)
        self.hide()

    def refresh(self):
        p = self.pane
        self.setVisible(bool(p._current_file and not p._in_image_mode and p._stack.currentIndex() == 0))
        self.encoding.setText(p._file_encoding.upper())
        self.eol.setText('CRLF' if p._file_eol == '\r\n' else 'LF')
        for btn, key in [(self.position, 'jump_line'), (self.stats, 'stats'),
                         (self.chapter, 'outline'), (self.encoding, 'copy_info'), (self.eol, 'copy_info')]:
            btn.setToolTip(t('editor.' + key))
            btn.setAccessibleName(btn.toolTip())
        self.schedule()
        self.update_cursor()

    def schedule(self):
        if not self.isHidden() and self.pane._md_preview_supported:
            self.timer.start(350)
        else:
            self.timer.stop()
            self.headings = []
            self.lines = []

    def index(self):
        self.headings = list(markdown_source.source_headings(self.editor.toPlainText().split('\n')))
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
        self.position.setText(f'{row + 1} : {len(cur.selectedText()) + 1}')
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
