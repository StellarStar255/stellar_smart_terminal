"""Viewport-only source overlays. They never modify the document or undo history."""
import re

from PyQt6.QtCore import QRectF, Qt, QUrl
from PyQt6.QtGui import QPainter, QTextLine
from PyQt6.QtWidgets import QApplication

import markdown_editing
import markdown_source
from utils import plain_url_at, utf16_length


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


class MarkdownLinkClicks:
    _link_modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
    _pressed_link = None

    def _source_target(self, block, offset):
        text = block.text()
        if '[' in text or '<img' in text.lower():
            # Reference definitions may be in another block. Reuse the index
            # across mouse moves, but never across edits or tab switches.
            lines, _, cache = markdown_editing.source_index(self)
            if 'links' not in cache:
                by_line = {}
                for link in markdown_source.links(lines):
                    by_line.setdefault(link.line, []).append(link)
                cache['links'] = by_line
            for link in cache['links'].get(block.blockNumber(), ()):
                if link.start <= offset < link.end:
                    return link.destination.name
        return plain_url_at(text, offset)

    def _web_link_at(self, event):
        if not event.modifiers() & self._link_modifiers or not self._markdown_pane():
            return
        cursor = self.cursorForPosition(event.pos())
        block = cursor.block()
        point = event.position() - self.blockBoundingGeometry(block).translated(self.contentOffset()).topLeft()
        layout = block.layout()
        line = layout.lineForTextPosition(cursor.positionInBlock())
        # The caret nearest the right half of the last glyph may belong
        # to the next visual line. Hit-test the line under the pointer.
        if line.isValid() and point.y() < line.y() and line.lineNumber() > 0:
            line = layout.lineAt(line.lineNumber() - 1)
        if not line.isValid() or not line.naturalTextRect().contains(point):
            return
        column = line.xToCursor(point.x(), QTextLine.CursorPosition.CursorOnCharacter)
        # Qt counts UTF-16 units, whereas Markdown offsets count Unicode characters.
        offset = len(block.text().encode('utf-16-le', 'surrogatepass')[:2 * column].decode('utf-16-le', 'ignore'))
        target = self._source_target(block, offset)
        if target:
            url = QUrl(target)
            if url.isValid() and url.scheme() in ('http', 'https') and url.host():
                return url

    def _reset_link_pointer(self):
        self._pressed_link = None
        if self.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor:
            self.viewport().setCursor(Qt.CursorShape.IBeamCursor)

    def mousePressEvent(self, event):
        self._pressed_link = None
        if event.button() == Qt.MouseButton.LeftButton:
            url = self._web_link_at(event)
            if url:
                self._pressed_link = (event.pos(), url, self.document().revision())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        if self._pressed_link:
            if (event.pos() - self._pressed_link[0]).manhattanLength() >= QApplication.startDragDistance():
                self._reset_link_pointer()
        elif not event.buttons():
            if self._web_link_at(event):
                self.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
            else:
                self._reset_link_pointer()

    def mouseReleaseEvent(self, event):
        pressed, self._pressed_link = self._pressed_link, None
        super().mouseReleaseEvent(event)
        if pressed and event.button() == Qt.MouseButton.LeftButton:
            pos, url, revision = pressed
            if ((event.pos() - pos).manhattanLength() < QApplication.startDragDistance()
                    and revision == self.document().revision() and url == self._web_link_at(event)):
                self._markdown_pane()._on_md_link_clicked(url)

    def keyReleaseEvent(self, event):
        if not event.modifiers() & self._link_modifiers:
            self._reset_link_pointer()
        super().keyReleaseEvent(event)
