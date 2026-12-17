"""Resize a visible split with a running PTY and a long prompt."""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QSplitter, QWidget

from terminal_widget import TerminalWidget

_APP = None


def test_split_prompt_pty(tmp_path):
    global _APP
    _APP = QApplication.instance() or QApplication([])
    splitter = QSplitter()
    term = TerminalWidget()
    splitter.addWidget(term)
    splitter.addWidget(QWidget())
    splitter.resize(1050, 450)
    splitter.show()
    prompt = "reader@atlas:~/library/fiction/illustrated/summer/collection$ "
    frames = []
    term._api_output_enabled = True
    term.raw_output_received.connect(frames.append)

    def wait_for(predicate):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            _APP.processEvents()
            if predicate():
                return
            time.sleep(.01)
        raise AssertionError((term.term_cols, term.screen.display, frames[-3:]))

    def resize(cols):
        left = round(cols * term.char_width) + 2 * term.PADDING
        splitter.setSizes([left, splitter.width() - splitter.handleWidth() - left])
        _APP.processEvents()
        term.flush_resize()
        wait_for(lambda: abs(term.term_cols - cols) <= 2)

    def visible():
        with term._screen_lock:
            # Bash may explicitly break before reaching the right edge.
            # Ignore only padding after hard breaks, preserving soft wraps.
            screen = term.screen
            return ''.join(row if screen.is_soft_wrapped(screen.buffer[y]) else row.rstrip()
                           for y, row in enumerate(screen.display)).strip()

    try:
        _APP.processEvents()
        term._update_terminal_size()
        wide = min(90, int(980 / term.char_width))
        resize(wide)
        if os.name == "nt":
            # ConPTY forwards geometry to console applications. Check the
            # child actually observes every new width, even without WINCH.
            child = """import os, time
from pathlib import Path
print('keep')
print(%r, end='', flush=True)
width = 0
while True:
    current = os.get_terminal_size().columns
    if width != current:
        width = current
        Path(str(width)).touch()
    time.sleep(.01)
""" % prompt
            command = [sys._base_executable, '-u', '-c', child]
        else:
            command = ['/usr/bin/env', '-i', 'TERM=xterm-256color',
                       'BASH_SILENCE_DEPRECATION_WARNING=1', 'PS1=' + prompt,
                       'HOME=' + str(tmp_path), '/bin/bash', '--norc', '-i']
        term.start_process(command, cwd=str(tmp_path))
        wait_for(lambda: prompt.strip() in visible())
        line = prompt.strip()
        if os.name != "nt":
            term._write_to_backend(b'echo pending')
            line = prompt + 'echo pending'
            wait_for(lambda: visible() == line)
        for cols in (35, 48, wide, 29, wide) * 2:
            frames.clear()
            if os.name == "nt":
                for marker in tmp_path.glob('[0-9]*'):
                    marker.unlink()
            resize(cols)
            if os.name == "nt":
                wait_for(lambda: (tmp_path / str(term.term_cols)).exists())
                wait_for(lambda: visible().startswith('keep') and visible()[4:].strip() == line)
            else:
                wait_for(lambda: 'reader@atlas' in ''.join(frames) and visible() == line)
            assert not term.screen.history.top
        if os.name != "nt":
            term._write_to_backend(b'\r')
            wait_for(lambda: 'pending' in [row.strip() for row in term.screen.display])
    finally:
        term.cleanup()
        splitter.close()
        splitter.deleteLater()
        _APP.processEvents()
