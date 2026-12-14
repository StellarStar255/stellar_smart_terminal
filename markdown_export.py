"""Standalone Markdown exports from an isolated, fully expanded Qt document."""
import base64
import html
import re
import os
from math import ceil
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QBuffer, QIODevice, QUrl, QSizeF, QRectF, QMarginsF, QRegularExpression, Qt
from PyQt6.QtGui import (QFont, QImage, QImageReader, QTextImageFormat, QPageSize, QPageLayout, QPainter, QPdfWriter, QTextCursor,
                         QTextTable, QTextDocumentFragment,
                         QTextDocument, QTextFormat)
from editor_highlighting import _MdCodeHighlighter
from file_persistence import atomic_writer
from i18n import t
from themes import THEMES
from markdown_source import heading_slugs
from markdown_layout import image_width_limit


def _png(image):
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(buffer, 'PNG'):
        raise OSError(t('editor.missing_image'))
    return 'data:image/png;base64,' + base64.b64encode(buffer.data()).decode('ascii')


def _relative_href(href, source, target):
    url = QUrl(href)
    if (not target or url.scheme() or url.authority() or not url.path()
            or url.path().startswith('/') or '\x00' in url.path()):
        return href
    path = Path(source).absolute().parent / url.path()
    try:
        relative = Path(os.path.relpath(path, Path(target).absolute().parent)).as_posix()
    except ValueError:  # No relative path between Windows drives.
        return href
    if url.path().endswith('/'):
        relative += '/'
    url.setPath(relative, QUrl.ParsingMode.DecodedMode)
    return url.toString(QUrl.ComponentFormattingOption.FullyEncoded)


def _media(pane, doc, page, target):
    pdf = page is not None
    # Never let a browser fetch an external image, or load active SVG content.
    edits = []
    resources = {}
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            fmt = fragment.charFormat()
            if fmt.isAnchor() and QUrl(fmt.anchorHref()).scheme().lower() not in ('', 'http', 'https', 'mailto'):
                fmt.setAnchorHref('')
                fmt.setAnchor(False)
                edits.append((fragment.position(), fragment.length(), fmt))
            elif fmt.isAnchor() and not pdf and target:
                fmt.setAnchorHref(_relative_href(fmt.anchorHref(), pane._current_file, target))
                edits.append((fragment.position(), fragment.length(), fmt))
            if fmt.isImageFormat():
                image_fmt = fmt.toImageFormat()
                path = pane._md_image_path(image_fmt.name())
                if path and path not in resources:
                    reader = QImageReader(path)
                    image = reader.read()
                    if not image.isNull():
                        name = f'export-image-{len(resources)}' if pdf else _png(image)
                        resources[path] = name, image.width(), image.height()
                        doc.addResource(QTextDocument.ResourceType.ImageResource, QUrl(name), image)
                if path not in resources:
                    edits.append((fragment.position(), fragment.length(), '[' + t('editor.missing_image') + ']'))
                else:
                    name, w, h = resources[path]
                    width = image_fmt.width() or (image_fmt.height() * w / h if image_fmt.height() else w)
                    height = image_fmt.height() or width * h / w
                    limit = image_width_limit(block, page.width() - 20 if pdf else 960, 4)
                    scale = min(1, limit / width)
                    if pdf:
                        scale = min(scale, (page.height() - 35) / height)
                    image_fmt.setName(name)
                    image_fmt.setWidth(width * scale)
                    image_fmt.setHeight(height * scale)
                    edits.append((fragment.position(), fragment.length(), image_fmt))
            it += 1
        block = block.next()
    for pos, length, fmt in reversed(edits):
        cursor = QTextCursor(doc)
        cursor.setPosition(pos)
        cursor.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
        if isinstance(fmt, str):
            cursor.insertText(fmt)
        else:
            cursor.setCharFormat(fmt)


# PDF font subsetting can omit bitmap/color glyphs. Match a whole displayed
# grapheme, including skin tones, joiners, flags and variation selectors.
_EMOJI = QRegularExpression(
    r'(?=\p{Emoji_Presentation}|\p{Extended_Pictographic}\x{fe0f}|[0-9#*]\x{fe0f}?\x{20e3})\X'
)


def _pdf_emoji(doc):
    replacements = []
    block = doc.begin()
    while block.isValid():
        text = block.text()
        if not text.isascii():
            matches = _EMOJI.globalMatch(text)
            while matches.hasNext():
                match = matches.next()
                if '\ufe0e' not in match.captured():
                    replacements.append((block.position() + match.capturedStart(),
                                         match.capturedLength(), match.captured()))
        block = block.next()

    cache = {}
    cursor = QTextCursor(doc)
    for pos, length, glyph in reversed(replacements):
        cursor.setPosition(pos)
        cursor.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
        source = cursor.charFormat()
        if glyph not in cache:
            image = QImage(112, 112, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            font = QFont(doc.defaultFont())
            font.setPixelSize(88)
            painter.setFont(font)
            painter.drawText(image.rect(), Qt.AlignmentFlag.AlignCenter, glyph)
            painter.end()
            name = f'export-emoji-{len(cache)}'
            doc.addResource(QTextDocument.ResourceType.ImageResource, QUrl(name), image)
            cache[glyph] = name
        fmt = QTextImageFormat()
        fmt.setName(cache[glyph])
        fmt.setProperty(QTextFormat.Property.ImageAltText, glyph)
        if source.isAnchor():
            fmt.setAnchor(True)
            fmt.setAnchorHref(source.anchorHref())
        size = (source.fontPointSize() or doc.defaultFont().pointSizeF()) * 96 / 72 * 1.15
        fmt.setWidth(size)
        fmt.setHeight(size)
        fmt.setVerticalAlignment(QTextImageFormat.VerticalAlignment.AlignMiddle)
        cursor.insertImage(fmt)


def _highlight(doc, theme):
    # QSyntaxHighlighter normally paints a layout overlay which toHtml omits.
    highlighter = _MdCodeHighlighter(doc, theme)
    highlighter.rehighlight()
    ranges = []
    block = doc.begin()
    while block.isValid():
        if block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeLanguage):
            for span in block.layout().formats():
                ranges.append((block.position() + span.start, span.length, span.format))
        block = block.next()
    highlighter.setDocument(None)
    cursor = QTextCursor(doc)
    cursor.beginEditBlock()
    for start, length, fmt in ranges:
        cursor.setPosition(start)
        cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
        cursor.mergeCharFormat(fmt)
    cursor.endEditBlock()


@dataclass(frozen=True)
class PageOptions:
    orientation: str = 'auto'
    size: int = 12
    margin: int = 15
    numbers: bool = True
    preview: bool = False


def _tables(frame):
    for child in frame.childFrames():
        if isinstance(child, QTextTable):
            yield child
        else:
            yield from _tables(child)


def _columns(width, size):
    # Reserve roughly eight Latin characters plus padding at 96 dpi.
    return max(2, int((width - 12) / (size * 6 + 10)))


def _layout(doc, options):
    margin = options.margin
    layout = QPageLayout(QPageSize(QPageSize.PageSizeId.A4), QPageLayout.Orientation.Portrait,
                         QMarginsF(margin, margin, margin, margin), QPageLayout.Unit.Millimeter)
    capacity = _columns(layout.paintRectPixels(96).width(), options.size)
    if options.orientation == 'landscape' or (options.orientation == 'auto'
            and any(table.columns() > capacity for table in _tables(doc.rootFrame()))):
        layout.setOrientation(QPageLayout.Orientation.Landscape)
    page = QSizeF(layout.paintRectPixels(96).size())
    if options.numbers:
        page.setHeight(page.height() - 28)
    return layout, page


def _paginate_tables(doc, max_columns, progress):
    """Split rendered cells so inline formatting survives. Repeat the key column."""
    for table in reversed(list(_tables(doc.rootFrame()))):
        fmt = table.format()
        fmt.setHeaderRowCount(1)
        fmt.setColumnWidthConstraints([])
        table.setFormat(fmt)
        if table.columns() <= max_columns:
            continue
        groups = ceil((table.columns() - 1) / (max_columns - 1))
        capacity = 1 + ceil((table.columns() - 1) / groups)
        last = table
        for start in range(capacity, table.columns(), capacity - 1):
            columns = [0, *range(start, min(start + capacity - 1, table.columns()))]
            cursor = QTextCursor(doc)
            cursor.setPosition(last.lastPosition() + 1)
            last = cursor.insertTable(table.rows(), len(columns), fmt)
            for row in range(table.rows()):
                if row % 32 == 0:
                    progress(15)
                for col, original in enumerate(columns):
                    cell = table.cellAt(row, original)
                    selection = cell.firstCursorPosition()
                    selection.setPosition(cell.lastCursorPosition().position(), QTextCursor.MoveMode.KeepAnchor)
                    dest = last.cellAt(row, col).firstCursorPosition()
                    dest.setBlockFormat(selection.blockFormat())
                    dest.insertFragment(QTextDocumentFragment(selection))
        table.removeColumns(capacity, table.columns() - capacity)


def _print(doc, layout, page, numbers, progress):
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    writer = QPdfWriter(buffer)
    writer.setResolution(96)
    writer.setPageLayout(layout)
    doc.setPageSize(page)
    painter = QPainter(writer)
    try:
        count = doc.pageCount()
        for n in range(count):
            progress(65 + 34 * n // count)
            if n and not writer.newPage():
                raise OSError(t('editor.export_failed'))
            top = n * page.height()
            painter.save()
            painter.translate(0, -top)
            rect = QRectF(0, top, page.width(), page.height())
            painter.setClipRect(rect)
            doc.drawContents(painter, rect)
            painter.restore()
            if numbers:
                painter.setFont(QFont(doc.defaultFont().family(), 9))
                painter.drawText(QRectF(0, page.height(), page.width(), 28),
                                 Qt.AlignmentFlag.AlignCenter, f'{n + 1} / {count}')
    finally:
        painter.end()
    del writer
    data = bytes(buffer.data())
    if not data.startswith(b'%PDF-') or not data.rstrip().endswith(b'%%EOF'):
        raise OSError(t('editor.export_failed'))
    return data


def render(pane, pdf, *, options=PageOptions(), target=None, progress=lambda value: None):
    progress(2)
    text = pane.export_text()
    theme = THEMES['浅色']
    doc = QTextDocument()
    doc.setUndoRedoEnabled(False)
    doc.setLayoutEnabled(False)
    font = QFont(pane.font())
    font.setPointSize(options.size if pdf else 12)
    doc.setDefaultFont(font)
    doc.setMarkdown(text, QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                    | QTextDocument.MarkdownFeature.MarkdownNoHTML)
    progress(10)
    pane._apply_image_widths(doc)
    pane._inline_md_html_images(doc)
    pane._apply_md_html_layout(doc)
    page = None
    if pdf:
        layout, page = _layout(doc, options)
        _paginate_tables(doc, _columns(page.width(), options.size), progress)
    progress(25)
    _media(pane, doc, page, target)
    progress(35)
    pane._prepare_md_blocks(doc, text)
    pane._polish_md_document(doc, export_theme=theme, export_size=font.pointSize())
    progress(55)
    _highlight(doc, theme)
    if pdf:
        _pdf_emoji(doc)
    doc.setLayoutEnabled(True)
    if not pdf:
        css = ('<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
               'img-src data:; style-src \'unsafe-inline\'"><style>'
               'body{max-width:960px;margin:2em auto;padding:0 1em;color:#222;background:white}'
               'img{max-width:100%;height:auto}pre{white-space:pre-wrap}table{border-collapse:collapse}'
               '</style>')
        slugs = iter(heading_slugs(doc))
        def heading(match):
            slug, _ = next(slugs, ('', 0))
            return match[0] + ' id="' + html.escape(slug, quote=True) + '"'
        page = re.sub(r'<h[1-6](?=[ >])', heading, doc.toHtml())
        return page.replace('<head>', '<head>' + css, 1).encode('utf-8')
    return _print(doc, layout, page, options.numbers, progress)


def save(pane, target, pdf, *, options=PageOptions()):
    target = Path(target)
    if target.resolve() == Path(pane._current_file).resolve():
        raise ValueError(t('editor.export_failed'))
    data = render(pane, pdf, options=options, target=target)
    with atomic_writer(target, binary=True) as stream:
        stream.write(data)


def configure(parent, initial=PageOptions()):
    from PyQt6.QtWidgets import (QDialog, QFormLayout, QDialogButtonBox, QCheckBox,
                                 QComboBox, QSpinBox)
    dialog = QDialog(parent)
    dialog.setWindowTitle(t('editor.export_pdf').rstrip('…'))
    form = QFormLayout(dialog)
    direction = QComboBox()
    for value in ('auto', 'portrait', 'landscape'):
        direction.addItem(t('editor.page_' + value), value)
    direction.setCurrentIndex(direction.findData(initial.orientation))
    form.addRow('A4', direction)
    size = QSpinBox()
    size.setRange(8, 20)
    size.setSuffix(' pt')
    size.setValue(initial.size)
    form.addRow(t('editor.page_font'), size)
    margin = QSpinBox()
    margin.setRange(5, 35)
    margin.setSuffix(' mm')
    margin.setValue(initial.margin)
    form.addRow(t('editor.page_margin'), margin)
    numbers = QCheckBox(t('editor.page_numbers'))
    numbers.setChecked(initial.numbers)
    form.addRow(numbers)
    preview = QCheckBox(t('editor.print_preview'))
    preview.setChecked(initial.preview)
    form.addRow(preview)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)
    accepted = dialog.exec()
    dialog.deleteLater()
    if accepted:
        return PageOptions(direction.currentData(), size.value(), margin.value(), numbers.isChecked(), preview.isChecked())
