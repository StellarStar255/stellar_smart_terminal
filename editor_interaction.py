"""Viewport-only source overlays. They never modify the document or undo history."""
import re

from PyQt6.QtCore import QRectF
from PyQt6.QtGui import QPainter
from utils import utf16_length


class SourceOverlays:
    focus_paragraph = False

    def set_paragraph_focus(self, enabled):
        self.focus_paragraph = enabled
        self.viewport().update()

    def _repaint_focus(self):
        if self.focus_paragraph:
            self.viewport().update()

    def paint_overlays(self):
        current = self.textCursor()
        size = current.selectionEnd() - current.selectionStart()
        word = current.selectedText() if 0 < size <= 96 and not self._search_selections else ''
        pattern = None
        if re.fullmatch(r'\w+', word):
            pattern = re.compile(r'(?<!\w)' + re.escape(word) + r'(?!\w)')
        if not self.focus_paragraph and not pattern:
            return
        viewport = self.viewport()
        first = self.document().findBlock(current.selectionStart()).blockNumber()
        last = self.document().findBlock(current.selectionEnd()).blockNumber()
        dim = self.palette().base().color()
        dim.setAlpha(94)
        tint = self.palette().highlight().color()
        tint.setAlpha(75)
        block = self.firstVisibleBlock()
        painter = QPainter(viewport)
        try:
            while block.isValid():
                bounds = self.blockBoundingGeometry(block).translated(self.contentOffset())
                if bounds.top() > viewport.height():
                    break
                if block.isVisible():
                    if self.focus_paragraph and not first <= block.blockNumber() <= last:
                        painter.fillRect(QRectF(0, bounds.y(), viewport.width(), bounds.height()), dim)
                    if pattern:
                        self._paint_occurrences(painter, block, bounds, pattern, current, tint)
                block = block.next()
        finally:
            painter.end()

    @staticmethod
    def _paint_occurrences(painter, block, bounds, pattern, current, tint):
        layout = block.layout()
        if not layout.lineCount():
            return
        text = block.text()
        offset = previous = 0
        for match in pattern.finditer(text):
            offset += utf16_length(text[previous:match.start()])
            previous = match.start()
            if block.position() + offset == current.selectionStart():
                continue
            end = offset + utf16_length(match[0])
            line = layout.lineForTextPosition(offset)
            if not line.isValid():
                continue
            while offset < end:
                stop = min(end, line.textStart() + line.textLength())
                if stop <= offset:
                    break
                left, right = (line.cursorToX(i)[0] for i in (offset, stop))
                painter.fillRect(QRectF(bounds.x() + min(left, right), bounds.y() + line.y(),
                                        abs(right - left), line.height()), tint)
                if stop == end:
                    break
                line = layout.lineAt(line.lineNumber() + 1)
                if not line.isValid():
                    break
                offset = stop
            offset = end
            previous = match.end()
