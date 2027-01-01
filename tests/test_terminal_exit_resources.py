"""Exited tabs keep their output, without retaining live terminal I/O resources."""
import os
import sys
import time
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6.QtWidgets import QApplication

from terminal_backend import IS_WINDOWS, create_backend
from terminal_widget import TerminalWidget

_APP = None


@pytest.fixture(scope='module')
def app():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    return _APP


def pump_until(app, predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    assert predicate()


@pytest.mark.skipif(IS_WINDOWS, reason='Unix PTY resources')
@pytest.mark.parametrize('reader_parse', [False, True])
def test_natural_exit_releases_io_but_preserves_final_output(app, monkeypatch, reader_parse):
    monkeypatch.setattr(TerminalWidget, 'PARSE_ON_READER_THREAD', reader_parse)
    widget = TerminalWidget()
    ended = []
    widget.session_ended.connect(lambda: ended.append(True))
    try:
        for attempt in range(3):
            ended.clear()
            ready, final = f'READY_{attempt}', f'FINAL_OUTPUT_{attempt}'
            widget.start_process([sys.executable, '-u', '-c',
                                  f'import sys; print({ready!r}); '
                                  f'sys.stdin.readline(); print({final!r})'])
            backend = widget._backend
            pump_until(app, lambda: ready in '\n'.join(widget.screen.display))
            widget.send_text('exit\r')
            writer = backend._input_writer
            assert writer is not None
            pump_until(app, lambda: bool(ended))
            assert not writer.thread.is_alive(), 'exited tab retained its input thread'
            assert backend._master_fd is None
            assert backend._wake_r is None and backend._wake_w is None
            assert backend._child_pid is None
            assert widget._backend is backend and widget.has_started()
            assert final in '\n'.join(widget.screen.display)
    finally:
        widget.cleanup()
        widget.deleteLater()


@pytest.mark.skipif(IS_WINDOWS, reason='Unix PTY integration')
@pytest.mark.parametrize('reader_parse', [False, True])
def test_paste_into_restarted_process_does_not_inherit_old_tui_modes(app, monkeypatch, reader_parse):
    monkeypatch.setattr(TerminalWidget, 'PARSE_ON_READER_THREAD', reader_parse)
    widget = TerminalWidget()
    ended = []
    widget.session_ended.connect(lambda: ended.append(True))
    modes = '\x1b[?1049h\x1b[?1;1000;1006;2004h\x1b[?25l'
    try:
        widget.start_process([sys.executable, '-u', '-c',
                              f'print("MAIN_OUTPUT"); print({modes!r} + "OLD_TUI")'])
        pump_until(app, lambda: bool(ended))
        assert widget.screen._in_alt_screen
        ended.clear()
        widget.start_process([sys.executable, '-u', '-c',
                              'import sys; print("NEW_READY"); '
                              'line=sys.stdin.readline(); '
                              'print("PASTE_OK" if line == "plain paste\\n" else "PASTE_ERROR")'])
        pump_until(app, lambda: 'NEW_READY' in '\n'.join(widget.screen.display))
        assert not widget._mouse_mode
        assert not widget.screen._in_alt_screen
        assert not widget.screen.cursor.hidden
        assert widget._write_paste(b'plain paste\r')
        pump_until(app, lambda: bool(ended))
        output = '\n'.join(widget.screen.display)
        assert 'MAIN_OUTPUT' in output and 'PASTE_OK' in output
        assert 'PASTE_ERROR' not in output
    finally:
        widget.cleanup()
        widget.deleteLater()


@pytest.mark.skipif(IS_WINDOWS, reason='Unix child reaping')
@pytest.mark.parametrize('idle_exit', [False, True])
def test_reaped_child_is_forgotten_before_exit_callback(idle_exit):
    backend = create_backend()
    backend._child_pid = 12345
    backend._running = True
    seen = []
    backend.on_exit = lambda status: seen.append((status, backend._child_pid))
    try:
        with patch('terminal_backend.select.select', return_value=([], [], [])), \
                patch('terminal_backend.os.waitpid', return_value=(12345, 0)), \
                patch('terminal_backend.os.kill') as kill:
            if idle_exit:
                backend._read_loop()
            else:
                backend._reap_child(wait=True)
            backend.stop()
        assert seen == [(0, None)]
        kill.assert_not_called()
    finally:
        backend._child_pid = None
        backend.stop()


@pytest.mark.skipif(IS_WINDOWS, reason='Unix PTY wake pipe')
def test_idle_reader_wakes_for_output_and_stop_before_reap_deadline():
    import terminal_backend

    backend = create_backend()
    backend._master_fd, backend._wake_r = 11, 12
    backend._child_pid = 12345
    backend._running = True
    received = []
    backend.on_output = received.append
    try:
        with (patch.object(terminal_backend, 'time') as clock,
              patch.object(terminal_backend.select, 'select',
                           side_effect=[([11], [], []), ([], [], []), ([12], [], [])]) as wait,
              patch.object(backend, '_read_master_once', return_value=b'fern'),
              patch.object(backend, '_master_has_data', return_value=False),
              patch.object(backend, '_reap_child'),
              patch.object(terminal_backend.os, 'waitpid', return_value=(0, 0)) as reap):
            clock.monotonic.side_effect = [0, 0, .75, 1, 1]
            backend._read_loop()
            assert received == [b'fern']
            assert [call.args[3] for call in wait.call_args_list] == [1, .25, 1]
            reap.assert_called_once_with(12345, os.WNOHANG)
    finally:
        backend._master_fd = backend._wake_r = backend._child_pid = None
        backend.stop()


@pytest.mark.skipif(IS_WINDOWS, reason='Unix PTY lifecycle')
def test_backend_can_retry_after_failed_exec_and_restart_after_stop(tmp_path):
    import threading
    import terminal_backend

    backend = create_backend()
    assert backend._wake_r is backend._wake_w is None
    try:
        assert not backend.start([str(tmp_path / 'missing-shell')])
        assert backend.start_error
        for _ in range(2):
            seen = threading.Event()
            backend.on_output = lambda data: seen.set()
            with patch.object(terminal_backend, 'scrub_packaging_env',
                              wraps=terminal_backend.scrub_packaging_env) as prepare:
                assert backend.start(['/bin/sh', '-c', 'echo ready; exec /bin/cat'])
                prepare.assert_called_once()
            assert not backend.start_error
            assert seen.wait(3), 'restarted reader did not deliver output'
            backend.stop()
            assert backend._wake_r is backend._wake_w is None
            assert backend._reader_thread is backend._child_pid is None
    finally:
        backend.stop()


@pytest.mark.skipif(IS_WINDOWS, reason='Unix PTY lifecycle')
def test_natural_exit_closes_old_descriptors_before_reusing_backend():
    import threading

    backend = create_backend()
    exited = threading.Event()
    backend.on_exit = lambda code: exited.set()
    try:
        assert backend.start(['/bin/sh', '-c', 'exit 0'])
        assert exited.wait(3)
        old_fds = {backend._master_fd, backend._wake_r, backend._wake_w}
        # Check close calls before descriptor numbers can be reused by the next shell.
        with patch.object(os, 'close', wraps=os.close) as close:
            assert backend.start(['/bin/cat'])
            closed = {call.args[0] for call in close.call_args_list}
        assert old_fds <= closed
        assert backend.write(b'new input\n')
    finally:
        backend.stop()


def test_restart_drops_previous_screen_and_its_row_factory(app):
    import gc
    import weakref

    term = TerminalWidget()
    try:
        term.stream.feed("cedar\x1b[?5h")
        previous = weakref.ref(term.screen)
        term._reset_process_screen()
        gc.collect()
        assert previous() is None
        assert term.screen.display[0].startswith("cedar")
        assert not term.screen.buffer[2].default.reverse
    finally:
        term.cleanup()
