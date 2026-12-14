"""Read-only Markdown surface. Keep controls outside selectable document text."""
import re
from bisect import bisect_left, bisect_right
from PyQt6.QtCore import Qt, QRect, pyqtSignal, QPoint, QPointF, QTimer
from PyQt6.QtGui import QTextCursor, QTextFormat, QTextLength, QColor, QImage, QPixmap, QPainter, QShortcut, QKeySequence
from PyQt6.QtWidgets import (QDialog, QGraphicsView, QGraphicsScene, QPushButton, QTextBrowser, QFrame, QHBoxLayout,
                             QLabel, QLineEdit, QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from i18n import t
from markdown_source import source_headings, LIST
from utils import utf16_length

PAD = QTextFormat.Property.UserProperty
FENCE_LINE = PAD + 42


class MarkdownBrowser(QTextBrowser):
    sourceRequested = pyqtSignal(int)
    copyRequested = pyqtSignal(int)
    navigate = pyqtSignal(bool)
    imageRequested = pyqtSignal(str)
    resizeRequested = pyqtSignal(int, str, int)
    _drag_image = None
    code_numbers = False
    taskRequested = pyqtSignal(int)
    foldChanged = pyqtSignal(int, bool)
    sectionsChanged = pyqtSignal()
    undoRequested = pyqtSignal(bool)

    def index_content(self):
        self.decorations = []
        self.tasks = []
        self.pending_tasks = []
        self.pending_index = 0
        self.headings = []
        self.code_counts = {}
        self.code_starts = []
        self.paths = {}
        block = self.document().begin()
        first = None
        while block.isValid():
            fmt = block.blockFormat()
            if fmt.marker().value and block.textList():
                self.tasks.append(block.blockNumber())
                if fmt.marker().name == 'Unchecked':
                    self.pending_tasks.append(block.blockNumber())
            if fmt.headingLevel() or fmt.stringProperty(PAD) == 'top':
                self.decorations.append(block.blockNumber())
            if fmt.headingLevel():
                self.headings.append(block.blockNumber())
            if fmt.stringProperty(PAD) == 'top':
                first = block.blockNumber() + 1
            elif fmt.stringProperty(PAD) == 'bottom' and first is not None:
                self.code_starts.append(first)
                self.code_counts[first] = block.blockNumber() - first
                first = None
            block = block.next()
        if self.folded_lines:
            for number in self.code_counts:
                fmt = self.document().findBlockByNumber(number - 1).blockFormat()
                if fmt.hasProperty(FENCE_LINE) and fmt.intProperty(FENCE_LINE) in self.folded_lines:
                    self.set_fold(number, True)
        folded = {self._section_keys[n] for n in self.collapsed if n in self._section_keys}
        self.refresh_heading_paths()
        self.collapsed = {n for n, key in self._section_keys.items() if key in folded}
        if self.collapsed:
            self._apply_sections()
        self.update_progress()

    def refresh_heading_paths(self):
        self.paths.clear()
        self._section_keys = {}
        parents = []
        counts = {}
        for n in self.headings:
            block = self.document().findBlockByNumber(n)
            level = block.blockFormat().headingLevel()
            while parents and parents[-1][0] >= level:
                parents.pop()
            key = (parents[-1][1] if parents else (), level, block.text())
            counts[key] = counts.get(key, 0) + 1
            self._section_keys[n] = (key, counts[key])
            self.paths[n] = ' › '.join([item[1][0][2] for item in parents] + [block.text()])
            parents.append((level, self._section_keys[n]))

    def fold_sections(self, collapsed):
        self.collapsed = set(self.headings) if collapsed else set()
        self._apply_sections()

    def toggle_section(self, number):
        self.collapsed.symmetric_difference_update({number})
        self._apply_sections()

    def _section_clicked(self):
        self.toggle_section(self.sender().property('heading'))

    def _apply_sections(self):
        # Keep nested section state and explicit code folds independent.
        doc = self.document()
        block = doc.begin()
        level = 0
        code_hidden = False
        while block.isValid():
            fmt = block.blockFormat()
            heading = fmt.headingLevel()
            if heading and heading <= level:
                level = 0
            pad = fmt.stringProperty(PAD)
            if pad:
                code_hidden = False
            visible = not (level or code_hidden)
            if visible != block.isVisible():
                block.setVisible(visible)
                block.setLineCount(int(visible))
            if not level and block.blockNumber() in self.collapsed:
                level = heading
            if pad == 'top' and fmt.hasProperty(FENCE_LINE):
                code_hidden = fmt.intProperty(FENCE_LINE) in self.folded_lines
            block = block.next()
        # Hidden blocks alone still leave Qt table borders and cell padding.
        # Remove the empty grid too, restoring its exact format when revealed.
        for table, _ in self.tables:
            if not table.firstCursorPosition().block().isVisible():
                if table not in self.hidden_tables:
                    self.hidden_tables[table] = table.format()
                    fmt = table.format()
                    fmt.setCellPadding(0)
                    fmt.setCellSpacing(0)
                    fmt.setBorder(0)
                    fmt.setTopMargin(0)
                    fmt.setBottomMargin(0)
                    fmt.setWidth(QTextLength(QTextLength.Type.VariableLength, 0))
                    table.setFormat(fmt)
            elif table in self.hidden_tables:
                table.setFormat(self.hidden_tables.pop(table))
        doc.markContentsDirty(0, doc.characterCount())
        doc.size()
        self.viewport().update()
        self.sectionsChanged.emit()

    def reveal_match(self, cursor):
        if not cursor.block().isVisible() and self.collapsed:
            depth = 7
            for n in reversed(self.headings[:bisect_left(self.headings, cursor.blockNumber())]):
                level = self.document().findBlockByNumber(n).blockFormat().headingLevel()
                if level < depth:
                    self.collapsed.discard(n)
                    depth = level
            self._apply_sections()
        if not cursor.block().isVisible():
            for first, count in self.code_counts.items():
                if first <= cursor.blockNumber() < first + count:
                    self.set_fold(first, False)
                    break

    def update_progress(self):
        bar = self.verticalScrollBar()
        count = len(self.tasks)
        width = min(125, self.width() // 2) if count else 0
        self.task_progress.setVisible(bool(count))
        if count:
            self.task_progress.setGeometry(0, self.height() - 23, width, 22)
            self.task_progress.setText(f'☑ {count - len(self.pending_tasks)}/{count}')
            self.task_progress.setEnabled(bool(self.pending_tasks))
            self.task_progress.setToolTip(t('editor.next_task'))
        self.progress.setGeometry(width, self.height() - 23, self.width() - width, 22)
        horizontal = self.horizontalScrollBar()
        arrows = ('← ' if horizontal.value() else '') + ('→ ' if horizontal.value() < horizontal.maximum() else '')
        self.progress.setVisible(bool(bar.maximum() or arrows))
        self.progress.setEnabled(bool(bar.maximum()))
        fraction = bar.value() / max(1, bar.maximum())
        self.track.setGeometry(0, 0, round(self.width() * fraction), 3)
        self.track.setVisible(bool(bar.maximum()))
        self.track.raise_()
        position = self.cursorForPosition(QPoint(self.viewport().width() // 2, 18)).blockNumber()
        index = bisect_right(self.headings, position) - 1
        title = self.paths.get(self.headings[index], '') if index >= 0 else ''
        end = f'{fraction:.0%}   ↑' if bar.maximum() else ''
        short = self.progress.fontMetrics().elidedText(
            title, Qt.TextElideMode.ElideLeft, max(0, self.viewport().width() - width - 105 - 20 * len(arrows)))
        self.progress.setText(f'{arrows}{short.replace("&", "&&")}   {end}')
        self.progress.setToolTip(title + '  ' + (t('editor.to_top') if end else '↔'))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'progress'):
            self.update_progress()

    def _toggle_fold(self):
        first = self.sender().property('firstLine')
        self.set_fold(first, self.document().findBlockByNumber(first).isVisible())

    def set_fold(self, first, folded):
        doc = self.document()
        block = doc.findBlockByNumber(first)
        header = block.previous().blockFormat()
        if header.hasProperty(FENCE_LINE):
            line = header.intProperty(FENCE_LINE)
            if folded:
                self.folded_lines.add(line)
            else:
                self.folded_lines.discard(line)
            self.foldChanged.emit(line, folded)
        start = block.position()
        for _ in range(self.code_counts.get(first, 0)):
            block.setVisible(not folded)
            block.setLineCount(0 if folded else 1)
            block = block.next()
        doc.markContentsDirty(start, block.position() - start)
        doc.size()
        self.viewport().update()

    def _task_hit(self, pos):
        block = self.cursorForPosition(pos).block()
        if not block.blockFormat().marker().value or not block.textList():
            return False
        cursor = QTextCursor(block)
        rect = self.cursorRect(cursor)
        # Qt paints list markers immediately before the first text line.
        if (rect.top() <= pos.y() <= rect.bottom()
                and 0 < rect.left() - pos.x() <= max(22, rect.height() * 1.5)):
            self.setFocus()
            self.taskRequested.emit(block.blockNumber())
            return True
        return False

    def image_offset(self, pos):
        point = QPointF(pos) + QPointF(self.horizontalScrollBar().value(),
                                      self.verticalScrollBar().value())
        doc = self.document()
        offset = doc.documentLayout().hitTest(point, Qt.HitTestAccuracy.ExactHit)
        return offset if offset >= 0 and doc.characterAt(offset) == '\ufffc' else -1

    def image_at(self, pos):
        offset = self.image_offset(pos)
        if offset < 0:
            return ''
        cursor = QTextCursor(self.document())
        cursor.setPosition(offset)
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        fmt = cursor.charFormat()
        return fmt.toImageFormat().name() if fmt.isImageFormat() else ''

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Undo) or event.matches(QKeySequence.StandardKey.Redo):
            self.undoRequested.emit(event.matches(QKeySequence.StandardKey.Redo))
            event.accept()
            return
        if (event.modifiers() == Qt.KeyboardModifier.AltModifier
                and event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right)):
            self.navigate.emit(event.key() == Qt.Key.Key_Right)
            event.accept()
            return
        super().keyPressEvent(event)

    def _image_edge(self, pos):
        offset = self.image_offset(pos)
        if offset < 0:
            return
        cursor = QTextCursor(self.document())
        cursor.setPosition(offset)
        left = self.cursorRect(cursor).left()
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        image = cursor.charFormat().toImageFormat()
        if image.width() >= 20 and abs(left + image.width() - pos.x()) <= 9:
            return offset, image.name(), round(image.width())

    def mouseMoveEvent(self, event):
        pos = event.position().toPoint()
        if self._drag_image:
            from PyQt6.QtWidgets import QToolTip
            width = self._drag_width(pos)
            QToolTip.showText(event.globalPosition().toPoint(), f'{width} px', self.viewport())
            return
        super().mouseMoveEvent(event)
        if not event.buttons() and self._image_edge(pos) and not self.anchorAt(pos):
            self.viewport().setCursor(Qt.CursorShape.SizeHorCursor)
        elif self.viewport().cursor().shape() == Qt.CursorShape.SizeHorCursor:
            self.viewport().unsetCursor()

    def _drag_width(self, pos):
        _, _, width, x, _ = self._drag_image
        return max(1, min(16384, width + pos.x() - x))

    def mouseReleaseEvent(self, event):
        if self._drag_image and event.button() == Qt.MouseButton.LeftButton:
            from PyQt6.QtWidgets import QToolTip
            offset, name, old, _, rev = self._drag_image
            width = self._drag_width(event.position().toPoint())
            self._drag_image = None
            QToolTip.hideText()
            self.viewport().unsetCursor()
            if self.document().revision() == rev:
                if abs(width - old) >= 3:
                    self.resizeRequested.emit(offset, name, width)
                else:
                    self.imageRequested.emit(name)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mousePressEvent(self, event):
        pos = event.position().toPoint()
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier
                and not self.anchorAt(pos)):
            self.sourceRequested.emit(self.cursorForPosition(pos).blockNumber())
            event.accept()
            return
        if (event.button() == Qt.MouseButton.LeftButton and not event.modifiers()
                and not self.anchorAt(pos)):
            if self._task_hit(pos):
                event.accept()
                return
            name = self.image_at(pos)
            if name:
                event.accept()
                edge = self._image_edge(pos)
                if edge:
                    self._drag_image = (*edge, pos.x(), self.document().revision())
                else:
                    self.imageRequested.emit(name)
                return
        super().mousePressEvent(event)

    def __init__(self):
        super().__init__()
        self.viewport().setMouseTracking(True)
        self._buttons = []
        self._fold_buttons = []
        self.folded_lines = set()
        self.collapsed = set()
        self._section_keys = {}
        self._section_buttons = []
        self.tables = []
        self.hidden_tables = {}
        self.sticky_table = None
        self.decorations = []
        self.tasks = []
        self.pending_tasks = []
        self.pending_index = 0
        self.headings = []
        self.code_counts = {}
        self.code_starts = []
        self.paths = {}
        self.task_progress = QPushButton(self)
        self.task_progress.hide()
        self.task_progress.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.track = QFrame(self)
        self.track.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.track.hide()
        self.progress = QPushButton(self)
        self.progress.hide()
        self.progress.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.progress.clicked.connect(lambda: self.verticalScrollBar().setValue(0))
        self.setViewportMargins(0, 0, 0, 23)
        self.verticalScrollBar().valueChanged.connect(self.update_progress)
        self.verticalScrollBar().rangeChanged.connect(self.update_progress)
        self.horizontalScrollBar().rangeChanged.connect(self.update_progress)
        self.horizontalScrollBar().valueChanged.connect(self.update_progress)
        self._copied = None
        self._feedback = QTimer(self)
        self._feedback.setSingleShot(True)
        self._feedback.timeout.connect(self.viewport().update)
        self.rule_color = QColor('#777777')

    def set_search_selections(self, selections):
        self.setExtraSelections(selections)

    def _copy_code(self):
        button = self.sender()
        self.copyRequested.emit(button.property('firstLine'))

    def copied(self, first):
        self._copied = (self.document().revision(), first)
        self._feedback.start(1400)
        self.viewport().update()

    def paintEvent(self, event):
        super().paintEvent(event)
        # Pool buttons for visible headers only, including on very long documents.
        viewport = self.viewport()
        # A hit at x=0 beside a large table may point to its very first
        # cell. Visit only indexed headings and code headers, never all cells.
        start = 0
        if self.decorations:
            visible = self.cursorForPosition(QPoint(0, 0)).blockNumber()
            start = max(0, bisect_left(self.decorations, visible) - 1)
        used = sections = 0
        painter = QPainter(viewport)
        painter.setPen(self.rule_color)
        for index in range(start, len(self.decorations)):
            block = self.document().findBlockByNumber(self.decorations[index])
            if not block.isValid():
                break
            if not block.isVisible():
                continue
            rect = self.cursorRect(QTextCursor(block))
            if rect.bottom() < 0:
                continue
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
                    fold = QPushButton(viewport)
                    fold.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                    fold.clicked.connect(self._toggle_fold)
                    self._fold_buttons.append(fold)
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
                fold = self._fold_buttons[used - 1]
                count = self.code_counts.get(first.blockNumber(), 0)
                fold.setProperty('firstLine', first.blockNumber())
                summary = ('▾ ' if first.isVisible() else '▸ ') + str(count)
                if fold.text() != summary:
                    fold.setText(summary)
                fold.setToolTip(t('editor.fold_code'))
                fw = min(viewport.width() // 3, fold.sizeHint().width()) if count > 1 else 0
                fold.setGeometry(5, rect.top(), fw, rect.height())
                fold.setVisible(fw > 0)
                width = min(viewport.width() - 14 - fw, button.sizeHint().width())
                button.setGeometry(viewport.width() - width - 8, rect.top(),
                                   max(1, width), rect.height())
                button.show()
            elif fmt.headingLevel():
                if sections == len(self._section_buttons):
                    button = QPushButton(self)
                    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                    button.clicked.connect(self._section_clicked)
                    self._section_buttons.append(button)
                button = self._section_buttons[sections]
                sections += 1
                button.setProperty('heading', block.blockNumber())
                button.setText('▸' if block.blockNumber() in self.collapsed else '▾')
                button.setToolTip(t('editor.fold_section'))
                point = viewport.mapTo(self, rect.topLeft())
                button.setGeometry(max(0, point.x() - 24), point.y(), 23, rect.height())
                button.setVisible(point.y() >= viewport.y() and rect.bottom() <= viewport.height()
                                  and self.horizontalScrollBar().value() == 0)
                if fmt.headingLevel() > 2:
                    continue
                cursor = QTextCursor(block)
                cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
                y = self.cursorRect(cursor).bottom() + 2
                painter.drawLine(4, y, viewport.width() - 5, y)
        if self.code_numbers and self.code_starts:
            self._paint_numbers(painter)
        self._paint_table_header(painter)
        painter.end()
        for button in self._section_buttons[sections:]:
            button.hide()
        for button in self._buttons[used:] + self._fold_buttons[used:]:
            button.hide()


    def _paint_numbers(self, painter):
        painter.save()
        font = self.font()
        font.setPointSizeF(max(7, self.font().pointSizeF() * .76))
        painter.setFont(font)
        painter.setPen(self.palette().text().color())
        painter.setOpacity(.7)
        top = self.cursorForPosition(QPoint(1, 0)).blockNumber()
        for i in range(max(0, bisect_right(self.code_starts, top) - 1), len(self.code_starts)):
            start = self.code_starts[i]
            block = self.document().findBlockByNumber(max(top, start))
            while block.isValid() and block.blockNumber() < start + self.code_counts[start]:
                if not block.isVisible():
                    break
                rect = self.cursorRect(QTextCursor(block))
                if rect.top() > self.viewport().height():
                    painter.restore()
                    return
                gutter = QRect(0, rect.top(), max(0, rect.left() - 9), rect.height())
                painter.drawText(gutter, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                 str(block.blockNumber() - start + 1))
                block = block.next()
        painter.restore()

    def _paint_table_header(self, painter):
        self.sticky_table = None
        if not self.tables:
            return
        layout = self.document().documentLayout()
        y = self.verticalScrollBar().value()
        for table, _ in self.tables:
            if table.rows() < 2 or not table.firstCursorPosition().block().isVisible():
                continue
            bounds = layout.frameBoundingRect(table)
            if not bounds.top() < y < bounds.bottom():
                continue
            second = self.cursorRect(table.cellAt(1, 0).firstCursorPosition())
            if second.top() > 0:
                continue
            height = self.fontMetrics().height() + 12
            top = min(0, int(bounds.bottom() - y) - height)
            self.sticky_table = table
            pad = round(table.format().cellPadding()) + 1
            for col in range(table.columns()):
                cursor = table.cellAt(0, col).firstCursorPosition()
                cell = layout.blockBoundingRect(cursor.block())
                left = round(cell.left()) - self.horizontalScrollBar().value() - pad
                rect = QRect(left, top, round(cell.width()) + 2 * pad, height)
                if rect.right() < 0:
                    continue
                if rect.left() >= self.viewport().width():
                    break
                painter.fillRect(rect, self.palette().base())
                painter.setPen(self.rule_color)
                painter.drawRect(rect)
                painter.setPen(self.palette().text().color())
                title = painter.fontMetrics().elidedText(cursor.block().text(),
                    Qt.TextElideMode.ElideRight, max(0, rect.width() - pad * 2))
                painter.drawText(rect.adjusted(pad, 0, -pad, 0), Qt.AlignmentFlag.AlignVCenter, title)
            break


def preview_lines(doc, lines):
    """Map rendered blocks monotonically, falling back to the surrounding paragraph."""
    def key(text):
        text = re.sub(r'!?\[([^\]]*)\]\([^)]*\)', r'\1', text)
        return re.sub(r'[^\w]+', '', text).replace('_', '')

    headings = iter(source_headings(lines))
    # List markers and checked boxes are decorations in QTextDocument.
    keys = [key(m['content'] if (m := LIST.fullmatch(line)) else line) for line in lines]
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
        elif not fmt.hasProperty(PAD) and (text or fmt.hasProperty(QTextFormat.Property.BlockCodeFence)):
            target = key(text)
            code = fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
            table = QTextCursor(block).currentTable()
            while current < len(lines) - 1 and not lines[current].strip() and not code:
                current += 1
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


_MIXED_BOUNDARY = re.compile(r'[\u3400-\u9fff](?=[A-Za-z0-9])|[A-Za-z0-9](?=[\u3400-\u9fff])')


def mixed_offsets(text, offset):
    """Qt character positions before Han/Latin boundaries. Never insert spaces into the text."""
    if text.isascii():
        return
    previous = 0
    for match in _MIXED_BOUNDARY.finditer(text):
        offset += utf16_length(text[previous:match.start()])
        previous = match.start()
        yield offset


def patch_line(doc, old, new, mapping, spacing=None, *, headings_changed=None):
    """Patch unambiguous plain text or code edits. Reparse structural changes."""
    if len(old) != len(new):
        return False
    edits = []
    for line, (before, after) in enumerate(zip(old, new)):
        if before == after:
            continue
        if len(edits) >= 128:
            return False
        edit = _line_change(doc, old, new, mapping, line)
        if not edit:
            return False
        edits.append(edit)
    if edits:
        changed_title = any(cursor.blockFormat().headingLevel() for cursor, _ in edits)
        batch = QTextCursor(doc)
        batch.beginEditBlock()
        for cursor, text in reversed(edits):
            fmt = cursor.charFormat()
            block = cursor.blockFormat()
            prose = not block.headingLevel() and not block.hasProperty(QTextFormat.Property.BlockCodeFence)
            if prose:
                fmt.clearProperty(QTextFormat.Property.FontLetterSpacing)
                fmt.clearProperty(QTextFormat.Property.FontLetterSpacingType)
            cursor.insertText(text, fmt)
            if prose and spacing is not None:
                for pos in mixed_offsets(text, cursor.block().position()):
                    cursor.setPosition(pos)
                    cursor.setPosition(pos + 1, QTextCursor.MoveMode.KeepAnchor)
                    cursor.mergeCharFormat(spacing)
        batch.endEditBlock()
        if changed_title and headings_changed:
            headings_changed()
    return True


def _line_change(doc, old, new, mapping, line):
    pos = bisect_left(mapping, line)
    while pos < len(mapping) and mapping[pos] == line:
        block = doc.findBlockByNumber(pos)
        if not block.blockFormat().hasProperty(PAD) and block.text():
            break
        pos += 1
    else:
        return False
    fmt = block.blockFormat()
    cursor = QTextCursor(block)
    if cursor.currentTable() or block.textList():
        return False
    if fmt.hasProperty(QTextFormat.Property.BlockCodeFence):
        if any(not s.strip() or s.lstrip().startswith(('`', '~', '>')) for s in (old[line], new[line])):
            return False
        before, after = '  ' + old[line], '  ' + new[line]
    else:
        prefix = r'(#{1,6}[ \t]+)' if fmt.headingLevel() else '()'
        pattern = re.compile(prefix + r'([^\W_][\w .,，。！？!、；：]*)(?<! )')
        # Qt strips trailing spaces on the last line of a paragraph. Never
        # simplify a hard line break inside a multiline paragraph.
        tail = line + 1 == len(old) or (not old[line + 1] and not new[line + 1])
        a, b = (pattern.fullmatch(value.rstrip(' ') if tail else value)
                for value in (old[line], new[line]))
        if not a or not b or a[1] != b[1] or '_' in old[line] + new[line]:
            return False
        if any(re.match(r'^\d{1,9}\.\s', m[2]) for m in (a, b)):
            return False
        before, after = a[2], b[2]
    if block.text() != before:
        return False
    # Replacing a whole line for one keystroke grows Qt's backing text buffer.
    # Only trim ASCII spans without mixed-script character formatting.
    if before.isascii() and after.isascii():
        start = 0
        while start < min(len(before), len(after)) and before[start] == after[start]:
            start += 1
        end = 0
        while end < min(len(before), len(after)) - start and before[-1 - end] == after[-1 - end]:
            end += 1
        cursor.setPosition(block.position() + start)
        cursor.setPosition(block.position() + len(before) - end, QTextCursor.MoveMode.KeepAnchor)
        return cursor, after[start:len(after) - end]
    cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
    return cursor, after


class HeadingTree(QTreeWidget):
    """Drag within one outline. The document edit, never Qt, reorders the items."""
    moved = pyqtSignal(int, int, bool)

    def __init__(self):
        super().__init__()
        self._pressed = None
        self._line = QFrame(self.viewport())
        self._line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._line.hide()

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        self._pressed = None
        item = self.itemAt(event.pos())
        if event.button() == Qt.MouseButton.LeftButton and item:
            self._pressed = (item.data(0, Qt.ItemDataRole.UserRole), event.pos())

    def mouseMoveEvent(self, event):
        if self._pressed is None or not event.buttons() & Qt.MouseButton.LeftButton:
            super().mouseMoveEvent(event)
            return
        if (event.pos() - self._pressed[1]).manhattanLength() < 6:
            return
        item = self.itemAt(event.pos())
        if not item:
            self._line.hide()
            return
        rect = self.visualItemRect(item)
        y = rect.bottom() if event.pos().y() >= rect.center().y() else rect.top()
        self._line.setGeometry(rect.left(), y - 1, rect.width(), 2)
        self._line.setStyleSheet('background:' + self.palette().highlight().color().name())
        self._line.show()

    def mouseReleaseEvent(self, event):
        pressed, self._pressed = self._pressed, None
        dragged = self._line.isVisible()
        self._line.hide()
        if not pressed or not dragged:
            super().mouseReleaseEvent(event)
            return
        item = self.itemAt(event.pos())
        if item and event.button() == Qt.MouseButton.LeftButton:
            after = event.pos().y() >= self.visualItemRect(item).center().y()
            self.moved.emit(pressed[0], item.data(0, Qt.ItemDataRole.UserRole), after)


class HeadingPanel(QFrame):
    """Navigable tree, keyed by document position so duplicate titles work."""
    jump = pyqtSignal(int)

    def __init__(self):
        super().__init__()
        self.setFixedWidth(212)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        row = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setClearButtonEnabled(True)
        self.pin = QPushButton()
        self.pin.setCheckable(True)
        row.addWidget(self.query, 1)
        row.addWidget(self.pin)
        layout.addLayout(row)
        self.tree = HeadingTree()
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(13)
        self.tree.setUniformRowHeights(True)
        self.tree.setExpandsOnDoubleClick(False)
        layout.addWidget(self.tree)
        self.empty = QLabel()
        layout.addWidget(self.empty)
        self.entries = []
        self.items = []
        self.positions = []
        self.query.textChanged.connect(self.filter_titles)
        self.query.returnPressed.connect(self._accept)
        self.tree.itemClicked.connect(self._jump)
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            shortcut = QShortcut(QKeySequence(key), self.tree)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(self._accept)
        self.apply_language()
        self.hide()

    def apply_language(self):
        self.pin.setText(t('editor.pin_outline'))
        self.query.setPlaceholderText(t('editor.find_heading'))
        self.empty.setText(t('editor.search_no_results'))

    def _jump(self, item):
        self.jump.emit(item.data(0, Qt.ItemDataRole.UserRole))

    def _accept(self):
        item = self.tree.currentItem()
        if item and not item.isHidden():
            self._jump(item)

    def populate(self, entries):
        if entries == self.entries and self.items:
            return
        collapsed = {data for data, item in zip(self.entries, self.items)
                     if item.childCount() and not item.isExpanded()}
        self.tree.clear()
        self.entries = entries
        self.items = []
        self.positions = []
        parents = [(0, self.tree.invisibleRootItem())]
        for data in entries:
            pos, level, title = data
            while parents[-1][0] >= level:
                parents.pop()
            item = QTreeWidgetItem(parents[-1][1], [title])
            item.setToolTip(0, title)
            item.setData(0, Qt.ItemDataRole.UserRole, pos)
            item.setExpanded(data not in collapsed)
            parents.append((level, item))
            self.items.append(item)
            self.positions.append(pos)
        self.filter_titles()

    def filter_titles(self):
        query = self.query.text().strip().casefold()
        first = None
        for item in self.items:
            match = query in item.text(0).casefold()
            item.setHidden(not match)
            if match and first is None:
                first = item
            if match and query:
                parent = item.parent()
                while parent:
                    parent.setHidden(False)
                    parent.setExpanded(True)
                    parent = parent.parent()
        self.empty.setVisible(first is None)
        self.tree.setVisible(first is not None)
        if first and query:
            self.tree.setCurrentItem(first)

    def mark(self, position):
        if not self.items or self.query.text() or self.tree.hasFocus():
            return
        item = self.items[max(0, bisect_right(self.positions, position) - 1)]
        parent = item.parent()
        while parent:
            if not parent.isExpanded():
                item = parent
            parent = parent.parent()
        if self.tree.currentItem() is not item:
            self.tree.setCurrentItem(item)
            self.tree.scrollToItem(item)


class _ImageCanvas(QGraphicsView):
    zoomChanged = pyqtSignal(float)

    def __init__(self, image, parent):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.scene().addPixmap(QPixmap.fromImage(image))
        self.setDragMode(self.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(self.ViewportAnchor.AnchorUnderMouse)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setBackgroundBrush(QColor('#202329'))
        self.fitting = True

    def set_zoom(self, value=None):
        self.fitting = value is None
        bounds = self.sceneRect()
        fit = min(1., max(1, self.width() - 8) / bounds.width(),
                  max(1, self.height() - 8) / bounds.height())
        factor = fit if self.fitting else min(16., max(min(.05, fit), value))
        ratio = factor / self.transform().m11()
        self.scale(ratio, ratio)
        self.zoomChanged.emit(factor)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self, 'fitting', False):
            self.set_zoom()

    def wheelEvent(self, event):
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            self.set_zoom(self.transform().m11() * 1.2 ** max(-4., min(4., delta / 120)))
            event.accept()
        else:
            super().wheelEvent(event)


class MarkdownImageViewer(QDialog):
    def __init__(self, parent, image, title, context_menu, paths=()):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(title)
        self.paths = paths
        self.index = 0
        self.image = image
        screen = self.screen().availableGeometry()
        self.resize(min(1100, int(screen.width() * .85)), min(800, int(screen.height() * .85)))
        layout = QVBoxLayout(self)
        self.canvas = canvas = _ImageCanvas(image, self)
        layout.addWidget(canvas, 1)
        canvas.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        canvas.customContextMenuRequested.connect(
            lambda pos: context_menu(self, canvas.viewport().mapToGlobal(pos)))
        bar = QHBoxLayout()
        layout.addLayout(bar)
        label = QLabel()
        canvas.zoomChanged.connect(lambda factor: label.setText(f'{factor:.0%}'))
        bar.addWidget(label)
        if len(paths) > 1:
            for step, key, text in [(-1, Qt.Key.Key_Left, '←'), (1, Qt.Key.Key_Right, '→')]:
                button = QPushButton(text)
                button.setAutoDefault(False)
                button.clicked.connect(lambda checked, n=step: self.advance(n))
                bar.addWidget(button)
                shortcut = QShortcut(QKeySequence(key), self)
                shortcut.activated.connect(lambda n=step: self.advance(n))
        bar.addStretch()
        for text, slot in [('−', lambda: canvas.set_zoom(canvas.transform().m11() / 1.25)),
                           ('+', lambda: canvas.set_zoom(canvas.transform().m11() * 1.25)),
                           ('100%', lambda: canvas.set_zoom(1)),
                           (t('editor.fit_image'), lambda: canvas.set_zoom()),
                           (t('common.close') + '  Esc', self.reject)]:
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(slot)
            bar.addWidget(button)
        canvas.set_zoom()

    def advance(self, step):
        from pathlib import Path
        for distance in range(1, len(self.paths)):
            index = (self.index + distance * step) % len(self.paths)
            image = QImage(self.paths[index])
            if image.isNull():
                continue
            self.index, self.image = index, image
            scene = self.canvas.scene()
            scene.clear()
            scene.addPixmap(QPixmap.fromImage(image))
            scene.setSceneRect(scene.itemsBoundingRect())
            self.canvas.set_zoom()
            self.setWindowTitle(f'{Path(self.paths[index]).name}   {index + 1}/{len(self.paths)}')
            break
