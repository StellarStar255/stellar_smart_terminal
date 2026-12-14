"""Offscreen document renderer. Only the parent process writes the destination."""
import json
import os
from pathlib import Path
import sys

from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QApplication
from i18n import set_language
from markdown_assets import image_path
from markdown_export import PageOptions, render
from markdown_layout import MarkdownLayoutMixin
from themes import THEMES


class Snapshot(MarkdownLayoutMixin):
    _focus_dialog = None

    def __init__(self, request):
        self._current_file = request['source']
        self._editor_point_size = request['size']
        self.theme = THEMES['浅色'].copy()
        self._font = QFont()
        self._font.fromString(request['font'])
        self._mono = QFont()
        self._mono.setFamilies(request['families'])
        self._text = request['text']

    def _md_image_path(self, name):
        return image_path(self._current_file, name)

    def export_text(self):
        return self._text

    def code_font(self):
        return self._mono

    def font(self):
        return self._font


def _pipe(stream, reading):
    if stream is not None:
        return stream.buffer
    # PyInstaller windowed builds on Windows leave Python's standard streams unset.
    if sys.platform == 'win32':
        import msvcrt
        import _winapi
        handle = _winapi.GetStdHandle(-10 if reading else -11)
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | (os.O_RDONLY if reading else os.O_WRONLY))
    else:
        fd = 0 if reading else 1
    return os.fdopen(fd, 'rb' if reading else 'wb', closefd=False)


def main():
    # Windows needs the native font database to embed searchable text.
    os.environ['QT_QPA_PLATFORM'] = 'windows' if sys.platform == 'win32' else 'offscreen'
    app = QApplication(['markdown-export'])
    request = json.load(_pipe(sys.stdin, True))
    output = _pipe(sys.stdout, False)
    set_language(request['language'])
    previous = 0

    def progress(value):
        nonlocal previous
        if value > previous:
            output.write(f'PROGRESS {value}\n'.encode())
            output.flush()
            previous = value

    data = render(Snapshot(request), request['pdf'], options=PageOptions(**request['options']),
                  target=Path(request['target']), progress=progress)
    output.write(f'DATA {len(data)}\n'.encode())
    output.write(data)
    output.flush()
    app.quit()
    return 0
