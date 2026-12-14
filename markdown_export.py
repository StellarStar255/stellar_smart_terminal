"""Standalone Markdown exports from an isolated, fully expanded Qt document."""
import base64
import html
import re
from pathlib import Path

from PyQt6.QtCore import QBuffer, QIODevice, QUrl
from PyQt6.QtGui import (QFont, QImageReader, QPageSize, QPdfWriter, QTextCursor,
                         QTextDocument, QTextFormat)
from editor_highlighting import _MdCodeHighlighter
from file_persistence import atomic_writer
from i18n import t
from themes import THEMES


def _png(image):
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(buffer, 'PNG'):
        raise OSError(t('editor.missing_image'))
    return 'data:image/png;base64,' + base64.b64encode(buffer.data()).decode('ascii')


def _media(pane, doc, pdf):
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
                    scale = min(1, 640 / width, 880 / height) if pdf else min(1, 960 / width)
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


def render(pane, pdf):
    text = pane.editor.toPlainText()
    theme = THEMES['浅色']
    doc = QTextDocument()
    doc.setUndoRedoEnabled(False)
    doc.setLayoutEnabled(False)
    font = QFont(pane.font())
    font.setPointSize(12)
    doc.setDefaultFont(font)
    doc.setMarkdown(text, QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                    | QTextDocument.MarkdownFeature.MarkdownNoHTML)
    pane._apply_image_widths(doc)
    pane._inline_md_html_images(doc)
    pane._apply_md_html_layout(doc)
    _media(pane, doc, pdf)
    pane._prepare_md_blocks(doc, text)
    pane._polish_md_document(doc, export_theme=theme)
    _highlight(doc, theme)
    doc.setLayoutEnabled(True)
    if not pdf:
        css = ('<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
               'img-src data:; style-src \'unsafe-inline\'"><style>'
               'body{max-width:960px;margin:2em auto;padding:0 1em;color:#222;background:white}'
               'img{max-width:100%;height:auto}pre{white-space:pre-wrap}table{border-collapse:collapse}'
               '</style>')
        slugs = iter(pane._heading_slugs(doc))
        def heading(match):
            slug, _ = next(slugs, ('', 0))
            return match[0] + ' id="' + html.escape(slug, quote=True) + '"'
        page = re.sub(r'<h[1-6](?=[ >])', heading, doc.toHtml())
        return page.replace('<head>', '<head>' + css, 1).encode('utf-8')
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    writer = QPdfWriter(buffer)
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setResolution(96)
    doc.print(writer)
    del writer
    data = bytes(buffer.data())
    if not data.startswith(b'%PDF-') or not data.rstrip().endswith(b'%%EOF'):
        raise OSError(t('editor.export_failed'))
    return data


def save(pane, target, pdf):
    target = Path(target)
    if target.resolve() == Path(pane._current_file).resolve():
        raise ValueError(t('editor.export_failed'))
    data = render(pane, pdf)
    with atomic_writer(target, binary=True) as stream:
        stream.write(data)
