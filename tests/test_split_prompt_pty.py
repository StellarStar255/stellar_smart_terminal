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
    nested = QSplitter()
    nested.addWidget(QWidget())
    splitter.addWidget(nested)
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

    def resize(container, cols):
        left = round(cols * term.char_width) + 2 * term.PADDING
        container.setSizes([left, container.width() - container.handleWidth() - left])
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
        resize(splitter, wide)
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
        for index, cols in enumerate((35, 48, wide, 29, wide) * 3):
            # Exercise the reparent/show/header path with a live child as
            # well as ordinary divider resizing. Finish back in the root.
            destination = nested if index >= 5 and cols != wide else splitter
            frames.clear()
            if os.name == "nt":
                for marker in tmp_path.glob('[0-9]*'):
                    marker.unlink()
            if term.parentWidget() is not destination:
                term.setParent(None)
                destination.insertWidget(0, term)
                term.show()
                term.set_pane_handle_visible(destination is nested)
            resize(destination, cols)
            if os.name == "nt":
                wait_for(lambda: (tmp_path / str(term.term_cols)).exists())
                wait_for(lambda: visible().startswith('keep') and visible()[4:].strip() == line)
            else:
                wait_for(lambda: 'reader@atlas' in ''.join(frames) and visible() == line)
            with term._screen_lock:
                history = [''.join(row[x].data for x in sorted(row)).rstrip()
                           for row in term.screen.history.top]
                if history:
                    print("Unexpected scrollback after resize", index, term.term_cols, term.term_rows, repr(frames))
                assert not history

        if os.name != "nt":
            term._write_to_backend(b'\r')
            wait_for(lambda: 'pending' in [row.strip() for row in term.screen.display])
    finally:
        term.cleanup()
        splitter.close()
        splitter.deleteLater()
        _APP.processEvents()


def test_moving_live_pane_sends_only_settled_size():
    """Moving a pane shows it before the destination splitter has its sizes."""
    from unittest.mock import Mock
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    global _APP
    _APP = QApplication.instance() or QApplication([])
    root = QSplitter()
    term = TerminalWidget()
    root.addWidget(term)
    nested = QSplitter(Qt.Orientation.Vertical)
    nested.addWidget(QWidget())
    root.addWidget(nested)
    root.resize(1200, 600)
    root.show()
    _APP.processEvents()
    term.flush_resize()
    backend = Mock()
    term._backend = backend
    try:
        for destination in (nested, root) * 3:
            backend.resize.reset_mock()
            previous = term.term_cols, term.term_rows
            term.setParent(None)
            destination.addWidget(term)
            term.show()
            term.set_pane_handle_visible(destination is nested)
            destination.setSizes([800, 400])
            # No transient size should reach the child, even if the shell
            # would answer two WINCH notifications in one read.
            backend.resize.assert_not_called()
            QTest.qWait(250)
            final = term.term_cols, term.term_rows
            assert final != previous
            backend.resize.assert_called_once_with(*final)
    finally:
        term._backend = None
        term.cleanup()
        root.close()
        root.deleteLater()
        _APP.processEvents()


def test_split_prompt_partial_redraw_after_resize():
    """Replay fragmented UTF-8 and a pane update through the visible Qt widget."""
    global _APP
    _APP = QApplication.instance() or QApplication([])
    term = TerminalWidget()
    try:
        term.resize(810, 410)
        term.show()
        _APP.processEvents()
        term.flush_resize()
        term._on_output(b"shell\x1b[?1049h")
        for width in (640, 860, 560, 810):
            previous = term.term_cols
            term.resize(width, 410)
            # X11 may still deliver a configure event for the previous size.
            # A repeated grid size keeps the previous frame's scroll margins.
            deadline = time.monotonic() + 3
            while True:
                _APP.processEvents()
                term.flush_resize()
                if term.width() == width and term.term_cols != previous:
                    break
                assert time.monotonic() < deadline, (width, term.width(), previous, term.term_cols)
                time.sleep(.01)
            cols = term.term_cols
            assert cols >= 16 and term.term_rows >= 5
            frame = ("\x1b[H\x1b[2J标题\r\n旧书\r\n目录\r\n新书\r\n状态"
                     "\x1b[1;4r\x1b[2S\x1b[3;1H⚠️ OK\x1b[4;1H> 查找"
                     f"\x1b[2;{cols - 1}H书\x1b[2;{cols - 1}H 新年")
            for byte in frame.encode():
                term._on_output(bytes([byte]))
            _APP.processEvents()
            rows = term.screen.display
            assert rows[0].rstrip() == "目录"
            assert rows[1].strip() == "新书"
            assert rows[2].rstrip() == "新年K"
            assert rows[3].rstrip() == "> 查找"
            assert rows[4].rstrip() == "状态"
            assert not term.grab().isNull()
        term._on_output(b"\x1b[r\x1b[?1049l")
        assert term.screen.display[0].strip() == "shell"
        assert not term.screen.history.top
    finally:
        term.cleanup()
        term.close()
        term.deleteLater()
