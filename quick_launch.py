"""Directory search and single-line result rendering for Quick Launch."""
from collections import defaultdict
import os
import re
from pathlib import Path

from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import QColor, QFont, QTextLayout, QTextOption
from PyQt6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

DETAIL_ROLE = Qt.ItemDataRole.UserRole + 1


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


def directory_results(directories, query, hints):
    """Stable ranking keeps history order within each match category."""
    needle = query.lower()
    words = needle.split()
    fragments = re.findall(r'[^/\\\s]+', needle)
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
            elif all(word in name for word in words):
                rank = 2
            else:
                rank = 3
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
        results.append((rank, (kind, path, label, detail)))
    if words:
        results.sort(key=lambda result: result[0])
    return [entry for _, entry in results]


class DirectoryDelegate(QStyledItemDelegate):
    """Keep Qt selection and hover styling while formatting literal matches."""

    def set_query(self, text):
        words = sorted(set(re.findall(r'[^/\\\s]+', text)), key=len, reverse=True)
        self.pattern = re.compile('|'.join(map(re.escape, words)), re.IGNORECASE) if words else None

    def paint(self, painter, option, index):
        split = index.data(DETAIL_ROLE)
        if split is None:
            return super().paint(painter, option, index)
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style()
        rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, opt.widget)
        text = opt.text
        opt.text = ''
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        layout = QTextLayout(text, opt.font)
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.NoWrap)
        options.setTextDirection(opt.direction)
        layout.setTextOption(options)
        formats = []

        def color(start, end, foreground, *, bold=False):
            span = QTextLayout.FormatRange()
            # Qt offsets count UTF-16 units, including the leading folder emoji.
            span.start = len(text[:start].encode('utf-16-le')) // 2
            span.length = len(text[start:end].encode('utf-16-le')) // 2
            span.format.setForeground(QColor(foreground))
            if bold:
                span.format.setFontWeight(QFont.Weight.Bold)
            formats.append(span)

        if split < len(text):
            color(split, len(text), '#e1e7ff' if selected else '#a6a8c1')
        if self.pattern:
            for hit in self.pattern.finditer(text):
                color(hit.start(), hit.end(), '#ffffff' if selected else '#ffdb91', bold=selected)
        layout.setFormats(formats)
        layout.beginLayout()
        line = layout.createLine()
        line.setLineWidth(rect.width())
        layout.endLayout()
        painter.save()
        painter.setClipRect(rect)
        painter.setPen(QColor('#ffffff' if selected else '#eaeaea'))
        layout.draw(painter, QPointF(rect.x() + 5, rect.y() + (rect.height() - line.height()) / 2))
        painter.restore()
