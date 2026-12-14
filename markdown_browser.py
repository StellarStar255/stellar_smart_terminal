"""Read-only Markdown surface. Keep controls outside selectable document text."""
import re
from PyQt6.QtCore import Qt, pyqtSignal, QPoint, QTimer
from PyQt6.QtGui import QTextCursor, QTextFormat, QColor, QPainter
from PyQt6.QtWidgets import QApplication, QPushButton, QTextBrowser

from i18n import t

PAD = QTextFormat.Property.UserProperty


class MarkdownBrowser(QTextBrowser):
    sourceRequested = pyqtSignal(int)

    def mousePressEvent(self, event):
        pos = event.position().toPoint()
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier
                and not self.anchorAt(pos)):
            self.sourceRequested.emit(self.cursorForPosition(pos).blockNumber())
            event.accept()
            return
        super().mousePressEvent(event)

    def __init__(self):
        super().__init__()
        self._buttons = []
        self._copied = None
        self._feedback = QTimer(self)
        self._feedback.setSingleShot(True)
        self._feedback.timeout.connect(self.viewport().update)
        self.rule_color = QColor('#777777')

    def set_search_selections(self, selections):
        self.setExtraSelections(selections)

    def _copy_code(self):
        button = self.sender()
        block = self.document().findBlockByNumber(button.property('firstLine'))
        lines = []
        while block.isValid() and not block.blockFormat().hasProperty(PAD):
            lines.append(block.text().removeprefix('  '))
            block = block.next()
        QApplication.clipboard().setText('\n'.join(lines))
        self._copied = (self.document().revision(), button.property('firstLine'))
        self._feedback.start(1400)
        self.viewport().update()

    def paintEvent(self, event):
        super().paintEvent(event)
        # Pool buttons for visible headers only, including on very long documents.
        viewport = self.viewport()
        block = self.cursorForPosition(QPoint(0, 0)).block()
        if block.previous().isValid():
            block = block.previous()
        used = 0
        painter = QPainter(viewport)
        painter.setPen(self.rule_color)
        while block.isValid():
            rect = self.cursorRect(QTextCursor(block))
            if rect.top() > viewport.height():
                break
            fmt = block.blockFormat()
            if fmt.stringProperty(PAD) == 'top':
                first = block.next()
                if used == len(self._buttons):
                    button = QPushButton(viewport)
                    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                    button.setCursor(Qt.CursorShape.PointingHandCursor)
                    button.clicked.connect(self._copy_code)
                    self._buttons.append(button)
                button = self._buttons[used]
                used += 1
                language = first.blockFormat().stringProperty(
                    QTextFormat.Property.BlockCodeLanguage).split()
                copied = (self._feedback.isActive() and
                          self._copied == (self.document().revision(), first.blockNumber()))
                label = t('llm.copy_success' if copied else 'explorer.copy')
                if language:
                    label = language[0][:18].replace('&', '&&') + '   ·   ' + label
                if button.text() != label:
                    button.setText(label)
                button.setProperty('firstLine', first.blockNumber())
                width = min(viewport.width() - 12, button.sizeHint().width())
                button.setGeometry(viewport.width() - width - 8, rect.top(),
                                   max(1, width), rect.height())
                button.show()
            elif fmt.headingLevel() in (1, 2):
                cursor = QTextCursor(block)
                cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
                y = self.cursorRect(cursor).bottom() + 2
                painter.drawLine(4, y, viewport.width() - 5, y)
            block = block.next()
        painter.end()
        for button in self._buttons[used:]:
            button.hide()


def source_headings(lines):
    """Collect ATX and Setext headings without rendering a hidden preview."""
    fence = ''
    previous = ''
    for index, line in enumerate(lines):
        if fence:
            if re.fullmatch(r' {0,3}' + fence[0] + '{%d,}' % len(fence) + r'[ \t]*', line):
                fence = ''
            continue
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})', line)
        if marker:
            fence = marker[1]
            previous = ''
            continue
        heading = re.match(r'^ {0,3}(#{1,6})[ \t]+(.+)', line)
        if heading:
            yield index, len(heading[1]), re.sub(r'\s+#+\s*$', '', heading[2]).strip()
            previous = ''
        elif previous and re.fullmatch(r' {0,3}(=+|-+)\s*', line):
            yield index - 1, 1 if '=' in line else 2, previous
            previous = ''
        else:
            previous = line.strip() if not line.startswith(('    ', '\t')) else ''


def preview_lines(doc, lines):
    """Map rendered blocks monotonically, falling back to the surrounding paragraph."""
    def key(text):
        text = re.sub(r'!?\[([^\]]*)\]\([^)]*\)', r'\1', text)
        return re.sub(r'[^\w]+', '', text).replace('_', '')

    headings = iter(source_headings(lines))
    keys = [key(line) for line in lines]
    current = 0
    block = doc.begin()
    result = []
    while block.isValid():
        fmt = block.blockFormat()
        text = block.text()
        if fmt.headingLevel():
            heading = next(headings, None)
            if heading:
                current = max(current, heading[0])
        elif not fmt.hasProperty(PAD):
            target = key(text)
            code = fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
            table = QTextCursor(block).currentTable()
            for index in range(current, min(len(lines), current + 32)):
                if code:
                    matched = lines[index].strip() == text.strip()
                elif table:
                    matched = target and target in keys[index]
                else:
                    matched = keys[index] and target.startswith(keys[index])
                if matched:
                    current = index
                    break
            result.append(current)
            if not table or table.cellAt(QTextCursor(block)).column() == table.columns() - 1:
                current = min(current + 1, len(lines) - 1)
            block = block.next()
            continue
        result.append(current)
        if fmt.headingLevel():
            current = min(current + 1, len(lines) - 1)
        block = block.next()
    return result


def fenced_sections(text):
    """Yield source lines for each fence. Qt drops boundaries between adjacent runs."""
    marker = ''
    body = []
    for line in text.split('\n'):
        if marker:
            stripped = line.lstrip(' ')
            if (len(line) - len(stripped) <= 3 and stripped.startswith(marker)
                    and not stripped.rstrip().strip(marker[0])):
                if body:
                    yield body
                marker = ''
                body = []
            else:
                body.append(line)
        else:
            match = re.match(r'^ {0,3}(`{3,}|~{3,})', line)
            if match:
                marker = match[1]
    if body:
        yield body
