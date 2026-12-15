"""Directory search and single-line result rendering for Quick Launch."""
from collections import defaultdict
import os
import re
import stat
from pathlib import Path

from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import QColor, QPainter, QPen, QTextLayout, QTextOption
from PyQt6.QtWidgets import QHBoxLayout, QLineEdit, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QToolButton

DETAIL_ROLE = Qt.ItemDataRole.UserRole + 1
STATUS_ROLE = Qt.ItemDataRole.UserRole + 2


def directory_error(path):
    """Return a localized message key, or an empty string for a usable directory."""
    try:
        info = os.stat(path)
        if not stat.S_ISDIR(info.st_mode):
            return "quick_launch.missing"
        if os.name == "posix" and not os.access(path, os.X_OK):
            return "msg.permission_denied"
    except PermissionError:
        return "msg.permission_denied"
    except (FileNotFoundError, NotADirectoryError):
        # Unmounted volumes and unavailable shares can also report ENOENT.
        if path.startswith(("/Volumes/", "/media/", "/run/media/", "/mnt/", "//", "\\\\")):
            return "quick_launch.unavailable"
        drive, _ = os.path.splitdrive(path)
        if drive and not os.path.isdir(drive + os.sep):
            return "quick_launch.unavailable"
        return "quick_launch.missing"
    except (OSError, ValueError, OverflowError):
        return "quick_launch.unavailable"
    return ""


class CrossButton(QToolButton):
    """A small, transparent cross with a larger click target."""

    def __init__(self, parent, *, listing=None):
        super().__init__(parent)
        self.listing = listing
        if listing is not None:
            listing.itemSelectionChanged.connect(self.update)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("background: transparent; border: none; padding: 0; font-size: 16px;")

    def paintEvent(self, event):
        item = self.listing.itemAt(self.geometry().center()) if self.listing is not None else None
        if self.underMouse() or self.isDown():
            color = QColor('#ff858d' if self.listing is not None else '#ffffff')
        elif item is not None and item.isSelected():
            color = QColor(255, 255, 255, 200)
        else:
            color = QColor('#c1c3d4')
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(self.width() / 2, self.height() / 2)
        radius = min(self.width(), self.height()) * 0.135
        pen = QPen(color, max(1.4, radius * 0.45))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(QPointF(-radius, -radius), QPointF(radius, radius))
        painter.drawLine(QPointF(-radius, radius), QPointF(radius, -radius))


class DirectorySearch(QLineEdit):
    def __init__(self):
        super().__init__()
        self.clear_button = CrossButton(self)
        self.clear_button.setFixedSize(26, 26)
        self.clear_button.hide()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(3, 0, 3, 0)
        layout.addStretch()
        layout.addWidget(self.clear_button)
        self.clear_button.clicked.connect(self.clear)
        self.textChanged.connect(self._update_clear)

    def sizeHint(self):
        # Text margins protect the input from the clear button. They must
        # not widen the popup and move the history buttons while typing.
        size = super().sizeHint()
        margins = self.textMargins()
        size.setWidth(size.width() - margins.left() - margins.right())
        return size

    def _update_clear(self, text):
        self.clear_button.setVisible(bool(text))
        margin = self.clear_button.width() if text else 0
        if self.isRightToLeft():
            self.setTextMargins(margin, 0, 0, 0)
        else:
            self.setTextMargins(0, 0, margin, 0)


def parent_hints(directories):
    """Use the shortest distinguishing parent suffix, even for nested duplicates."""
    groups = defaultdict(list)
    for kind, path, _ in directories:
        if kind != 'manage':
            groups[os.path.basename(path).casefold()].append(path)
    hints = {}
    for paths in groups.values():
        if len(paths) < 2:
            continue
        pending = paths
        depth = 1
        while pending:
            by_suffix = defaultdict(list)
            for path in pending:
                parts = Path(path).parent.parts
                suffix = os.path.join(*parts[-depth:]) if parts else '.'
                hints[path] = suffix
                if depth < len(parts):
                    by_suffix[suffix.casefold()].append(path)
            pending = [path for group in by_suffix.values() if len(group) > 1 for path in group]
            depth += 1
    return hints


def _word_order(name, words, phrase):
    """Adjacent tokens, then ordered occurrences, then any order."""
    if phrase in re.sub(r'[_\s-]+', ' ', name):
        return 0
    offset = 0
    for word in words:
        start = name.find(word, offset)
        if start < 0:
            return 2
        offset = start + len(word)
    return 1


def directory_results(directories, query, hints):
    """Stable ranking keeps history order within each match category."""
    needle = query.lower()
    words = needle.split()
    phrase = re.sub(r'[_\s-]+', ' ', needle)
    fragments = re.findall(r'[^/\\\s]+', needle)
    starts = [re.compile(r'(?:^|[_\s-])' + re.escape(word)) for word in words]
    results = []
    for kind, path, label in directories:
        detail = hints.get(path, '')
        rank = 0
        if words:
            if kind == 'manage':
                continue
            haystack = (path + ' ' + label).lower()
            if not all(word in haystack for word in words):
                continue
            name = (os.path.basename(path) or path).lower()
            if name == needle:
                rank = 0
            elif name.startswith(needle):
                rank = 1
            elif all(pattern.search(name) for pattern in starts):
                rank = 2
            elif all(word in name for word in words):
                rank = 3
            else:
                rank = 4
            missing = [word for word in fragments if word not in label.lower()]
            if missing and not all(word in detail.lower() for word in missing):
                parent = Path(path).parent
                parts = parent.parts
                # Show the nearest relevant ancestor, omitting unrelated prefixes.
                for start in reversed(range(len(parts))):
                    detail = os.path.join(*parts[start:])
                    if all(word in detail.lower() for word in missing):
                        break
            if missing and detail and not detail.endswith(os.sep):
                detail += os.sep
            if len(words) > 1:
                # All name matches precede parent-only matches. Within them
                # prefer the query order, then use the existing boundary rank.
                order = _word_order(path.lower() if rank == 4 else name, words, phrase)
                rank = (rank == 4, order, rank)
        results.append((rank, (kind, path, label, detail)))
    if words:
        results.sort(key=lambda result: result[0])
    return [entry for _, entry in results]


class DirectoryDelegate(QStyledItemDelegate):
    """Scroll complete labels behind a fixed remove-button column."""

    def __init__(self, listing, remove_button):
        super().__init__(listing)
        self.remove_button = remove_button
        self.row_height = None
        self.keyboard_pointer = None

    def remove_size(self, height):
        return min(height - 4, max(22, self.remove_button.fontMetrics().height() + 4))

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if self.row_height is not None:
            size.setHeight(self.row_height)
        data = index.data(Qt.ItemDataRole.UserRole)
        if data and data[0] == 'history':
            size.setWidth(size.width() + self.remove_size(size.height()))
        return size

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        if self.keyboard_pointer is not None:
            opt.state &= ~QStyle.StateFlag.State_MouseOver
        viewport = opt.widget.viewport().rect()
        # Clamp each row separately so short neighbours never scroll out of sight.
        row = opt.rect
        if row.left() < 0:
            overflow = max(0, self.sizeHint(option, index).width() - viewport.width())
            row.setLeft(max(row.left(), -overflow))
        row.setRight(viewport.right())
        opt.rect = row
        data = index.data(Qt.ItemDataRole.UserRole)
        if not data or data[0] not in ('current', 'history'):
            return super().paint(painter, opt, index)
        self.initStyleOption(opt, index)
        style = opt.widget.style()
        rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, opt.widget)
        clip = rect.intersected(viewport)
        if data[0] == 'history':
            limit = opt.widget.viewport().width() - self.remove_size(opt.rect.height()) - 8
            clip.setRight(min(clip.right(), limit))
        text = opt.text
        split = index.data(DETAIL_ROLE) or len(text)
        opt.text = ''
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        layout = QTextLayout(text, opt.font)
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.NoWrap)
        options.setTextDirection(opt.direction)
        layout.setTextOption(options)
        formats = []
        for start, end in ((0, index.data(STATUS_ROLE) or 0), (split, len(text))):
            if start == end:
                continue
            hint = QTextLayout.FormatRange()
            # Qt offsets count UTF-16 units, including the leading folder emoji.
            hint.start = len(text[:start].encode('utf-16-le')) // 2
            hint.length = len(text[start:end].encode('utf-16-le')) // 2
            hint.format.setForeground(QColor('#e1e7ff' if selected else '#a6a8c1'))
            formats.append(hint)
        layout.setFormats(formats)
        layout.beginLayout()
        line = layout.createLine()
        line.setLineWidth(rect.width())
        layout.endLayout()
        painter.save()
        painter.setClipRect(clip)
        painter.setPen(QColor('#ffffff' if selected else '#eaeaea'))
        layout.draw(painter, QPointF(rect.x() + 5, rect.y() + (rect.height() - line.height()) / 2))
        painter.restore()
