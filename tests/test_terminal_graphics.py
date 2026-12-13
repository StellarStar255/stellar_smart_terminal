"""Codex-style Kitty PNG uploads, placement, painting and cleanup."""

import base64
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6.QtCore import QBuffer, QIODevice
from PyQt6.QtGui import QColor, QImage, QPainter
from PyQt6.QtWidgets import QApplication

from terminal_graphics import Placement
from terminal_widget import TerminalWidget


_APP = None


@pytest.fixture
def terminal():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    widget = TerminalWidget()
    yield widget
    widget.cleanup()
    widget.deleteLater()
    _APP.processEvents()


def command(controls, payload=''):
    return f'\x1b_G{controls};{payload}\x1b\\'


def red_png():
    image = QImage(4, 8, QImage.Format.Format_RGB32)
    image.fill(0xffff0000)
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, 'PNG')
    return base64.b64encode(bytes(buffer.data())).decode('ascii')


@pytest.mark.parametrize('quiet', ['', ',q=2', ',q=1', ',q=0'])
def test_chunked_upload_uses_cursor_and_paints_image(terminal, quiet):
    payload = red_png()
    first = '\x1b[4;3H' + command('a=T,t=d,f=100,c=2,r=3,i=7,q=2,C=1,m=1', payload[:32])
    terminal._process_output_text(first[:-1])
    terminal._process_output_text(first[-1:])
    assert not terminal.screen.graphics.placements
    terminal._process_output_text(command('m=1' + quiet, payload[32:64]))
    assert not terminal.screen.graphics.placements
    terminal._process_output_text(command('m=0' + quiet, payload[64:]) + 'x')
    assert terminal.screen.graphics.placements == {7: Placement(2, 3, 2, 3)}
    assert terminal.screen.buffer[3][2].data == 'x'

    frame = QImage(300, 300, QImage.Format.Format_RGB32)
    frame.fill(0)
    painter = QPainter(frame)
    terminal._draw_terminal_graphics(painter)
    painter.end()
    x, _ = terminal._col_tile(2)
    y, _ = terminal._row_tile(3)
    assert frame.pixelColor(x + 1, y + 1).name() == '#ff0000'
    assert frame.pixelColor(x - 1, y + 1).name() == '#000000'


def test_image_only_output_schedules_frame_without_text_activity(terminal):
    packets = []
    terminal._output_activity.connect(lambda *args: packets.append(args))
    terminal._process_output_text(command('a=T,f=100,i=9,c=2,r=2', red_png()))
    assert terminal.refresh_timer.isActive()
    assert not terminal._output_buffer_timer.isActive()
    assert not packets
    assert 9 in terminal.screen.graphics.placements


def test_resize_reuse_delete_and_screen_switch(terminal):
    terminal._process_output_text(command('a=T,f=100,i=9,c=2,r=2', red_png()))
    graphics = terminal.screen.graphics
    terminal.screen.resize(columns=terminal.screen.columns + 1)
    assert not graphics.placements and 9 in graphics.images
    terminal._process_output_text(command('a=d,d=i,i=9') + '\x1b[5;2H'
                                  + command('a=p,i=9,c=4,r=3,C=1'))
    assert graphics.placements == {9: Placement(1, 4, 4, 3)}
    terminal._process_output_text(command('a=d,d=I,i=9'))
    assert not graphics.placements and not graphics.images

    terminal._process_output_text('\x1b[?1049h' + command('a=T,f=100,i=1,c=1,r=1', red_png())
                                  + '\x1b[?1049l')
    assert not graphics.placements and not graphics.images


def test_ignores_invalid_data_and_file_transmission(terminal):
    controls = 'a=T,f=100,i=1,c=2,r=2'
    terminal._process_output_text(command(controls, '%%%') + command(controls + ',t=f', red_png()))
    assert not terminal.screen.graphics.images


@pytest.mark.parametrize('extra', ['q=3', 't=f', 'i=42', 'a=X', 'q=2,t=f'])
def test_invalid_continuation_cancels_upload(terminal, extra):
    payload = red_png()
    send = terminal._process_output_text
    send(command('a=T,f=100,i=7,c=2,r=3,m=1', payload[:32]))
    send(command('m=0,' + extra, payload[32:]))
    send(command('m=0,q=2', payload[32:]))
    assert not terminal.screen.graphics.images


def test_resize_during_chunked_upload_retains_image_for_repositioning(terminal):
    payload = red_png()
    screen = terminal.screen
    send = terminal._process_output_text
    send(command('a=T,t=d,f=100,i=27,c=2,r=3,m=1', payload[:32]))
    screen.resize(columns=screen.columns + 2)
    send(command('m=0', payload[32:]))
    send(command('a=d,d=i,i=27') + '\x1b[6;4H' + command('a=p,i=27,c=3,r=2'))
    assert screen.graphics.placements == {27: Placement(3, 5, 3, 2)}

    # A real screen reset still cancels the unfinished transmission.
    send(command('a=T,t=d,f=100,i=28,c=2,r=3,m=1', payload[:32]))
    screen.reset()
    send(command('m=0', payload[32:]))
    assert not screen.graphics.images
    assert not screen.graphics.placements


def test_pasted_preview_tracks_placeholder_and_preserves_file(terminal, tmp_path):
    from PyQt6.QtTest import QTest
    from unittest.mock import Mock

    terminal.resize(800, 540)
    terminal.show()
    QTest.qWait(180)
    backend = Mock(is_running=True)
    terminal._backend = backend
    terminal._process_output_text('\x1b[?2004h')
    sample = tmp_path / 'sample.png'
    marker = '\x1b[3;3H[Image\x1b[4;3H#1]\x1b[7;1H› [Image #1]'
    for color in ('#d52115', '#165db3'):
        image = QImage(4096, 2100, QImage.Format.Format_RGB32)
        image.fill(QColor(color))
        assert image.save(str(sample))
        original = sample.read_bytes()
        terminal._paste_file_paths([str(sample)])
        expected = terminal._quote_pasted_path(str(sample)).encode()
        backend.write.assert_called_with(b'\x1b[200~' + expected + b' \x1b[201~')
        terminal._process_output_text(marker)
        x, width = terminal._col_tile(2, 6)
        y, height = terminal._row_tile(2, 3)

        def center():
            frame = terminal.grab().toImage()
            ratio = frame.devicePixelRatio()
            return frame.pixelColor(int((x + width / 2) * ratio), int((y + height / 2) * ratio)).name()

        for _ in range(150):
            if center() == color:
                break
            QTest.qWait(20)
        assert center() == color
        assert sample.read_bytes() == original
        terminal._process_output_text('\x1b[2J\x1b[7;1H› ')
        assert center() != color
        assert not terminal._paste_thumbnails
    terminal._backend = None


def test_multiline_preview_follows_prompt_not_cursor(terminal):
    from unittest.mock import Mock
    from terminal_graphics import paste_preview_slots

    terminal._backend = Mock(is_running=True)
    send = terminal._process_output_text
    send('\x1b[?2004h')
    terminal._remember_paste_image('lake.png')
    entries = terminal._paste_thumbnails
    send('\x1b[3;3H[Image\x1b[4;3H#1]\x1b[7;1H› notes\x1b[11;3H[Image #1]')
    for cursor in (11, 7, 20, 8):
        send(f'\x1b[{cursor};3H')
        assert list(paste_preview_slots(terminal.screen, entries)) == [(1, Placement(2, 2, 6, 3))]
    for key in (b'\n', b'\x15'):
        assert terminal._write_to_backend(key)
        assert len(list(paste_preview_slots(terminal.screen, entries))) == 1
    assert terminal._write_to_backend(b'\r')
    assert not entries
    terminal._backend = None


@pytest.mark.parametrize('key, column', [(b'\x1b[3~', 3), (b'\x7f', 13), (b'\x15', 13)])
def test_preview_renumber_after_first_attachment_deleted(terminal, key, column):
    from unittest.mock import Mock
    from terminal_graphics import paste_preview_slots

    terminal._backend = Mock(is_running=True)
    send = terminal._process_output_text
    send('\x1b[?2004h')
    for path in ('red.png', 'blue.png'):
        terminal._remember_paste_image(path)
    entries = terminal._paste_thumbnails
    send('\x1b[3;3H[Image [Image\x1b[4;3H#1]    #2]\x1b[7;1H› [Image #1] [Image #2]')
    send(f'\x1b[7;{column}H')
    assert len(list(paste_preview_slots(terminal.screen, entries))) == 2
    assert terminal._write_to_backend(key)
    # A paint before the PTY echo must not remove anything.
    assert len(list(paste_preview_slots(terminal.screen, entries))) == 2
    terminal._remember_paste_image('pending.png')
    send('\x1b[2J\x1b[3;3H[Image\x1b[4;3H#1]\x1b[7;1H›  [Image #1]')
    assert list(paste_preview_slots(terminal.screen, entries)) == [(1, Placement(2, 2, 6, 3))]
    assert [entry.path for entry in entries] == ['blue.png', 'pending.png']
    terminal._backend = None


def test_wrapped_label_survives_partial_resize_frame(terminal):
    from terminal_graphics import paste_preview_slots

    send = terminal._process_output_text
    send('\x1b[?2004h')
    for path in ('reef.png', 'sand.png'):
        terminal._remember_paste_image(path)
    entries = terminal._paste_thumbnails
    send('\x1b[3;3H[Image [Image\x1b[4;3H#1]    #2]\x1b[7;1H› [Image #1] [Image\x1b[8;3H#2]')
    assert [n for n, _ in paste_preview_slots(terminal.screen, entries)] == [1, 2]
    send('\x1b[7;1H\x1b[J› [Image #1]')
    assert [n for n, _ in paste_preview_slots(terminal.screen, entries)] == [1]
    send('\x1b[7;1H\x1b[J› draft')
    assert not list(paste_preview_slots(terminal.screen, entries))
    assert len(entries) == 2
    send('\x1b[7;1H› [Image #1]')
    send('\x1b[8;3H[Image #2]')
    assert [n for n, _ in paste_preview_slots(terminal.screen, entries)] == [1, 2]
    assert [entry.path for entry in entries] == ['reef.png', 'sand.png']


@pytest.mark.parametrize('writes, expected', [
    ([b'\x7f'], ['sun.png', 'rain.png']),
    ([b'\x7f', b'\x7f'], ['rain.png']),
    ([b'\x7f\x7f'], ['rain.png']),
])
def test_backspace_and_repaste_before_redraw(terminal, writes, expected):
    from unittest.mock import Mock
    from terminal_graphics import paste_preview_slots

    terminal._backend = Mock(is_running=True)
    terminal._process_output_text('\x1b[?2004h')
    terminal._remember_paste_image('sun.png')
    terminal._process_output_text('\x1b[3;3H[Image\x1b[4;3H#1]\x1b[7;1H› [Image #1] ')
    entries = terminal._paste_thumbnails
    assert len(list(paste_preview_slots(terminal.screen, entries))) == 1
    for data in writes:
        assert terminal._write_to_backend(data)
    terminal._remember_paste_image('rain.png')
    assert [entry.path for entry in entries] == expected
    terminal._backend = None


@pytest.mark.parametrize('column, writes, expected', [
    (3, [b'\x1b[3~'] * 3, ['plum.png']),
    (3, [b'\x1b[3~' * 3], ['plum.png']),
    (3, [b'\x1b[3~'] * 2, ['lime.png', 'plum.png']),
    (36, [b'\x17'], ['rose.png', 'lime.png']),
    (36, [b'\x17'] * 2, ['rose.png']),
    (41, [b'\x17'], ['rose.png', 'lime.png', 'plum.png']),
    (41, [b'\x17'] * 2, ['rose.png', 'lime.png']),
])
def test_attachment_edits_before_next_frame(terminal, column, writes, expected):
    from unittest.mock import Mock
    from terminal_graphics import paste_preview_slots

    terminal._backend = Mock(is_running=True)
    terminal._process_output_text('\x1b[?2004h')
    for path in ('rose.png', 'lime.png', 'plum.png'):
        terminal._remember_paste_image(path)
    terminal._process_output_text(
        '\x1b[3;3H[Image [Image [Image\x1b[4;3H#1]    #2]    #3]'
        f'\x1b[7;1H› [Image #1] [Image #2] [Image #3] notes\x1b[7;{column}H')
    entries = terminal._paste_thumbnails
    assert len(list(paste_preview_slots(terminal.screen, entries))) == 3
    for data in writes:
        assert terminal._write_to_backend(data)
    terminal._remember_paste_image('snow.png')
    assert [entry.path for entry in entries] == expected + ['snow.png']
    terminal._backend = None


@pytest.mark.parametrize('target', ['i', 'I'])
@pytest.mark.parametrize('deleted_id', [7, 8])
def test_delete_during_upload(target, deleted_id):
    from terminal_graphics import TerminalGraphics

    graphics = TerminalGraphics()
    data = red_png()
    graphics.handle('a=T,f=100,i=7,c=2,r=3,m=1;' + data[:32], 4, 5)
    graphics.handle(f'a=d,d={target},i={deleted_id},q=2;', 0, 0)
    graphics.handle('m=0,q=2;' + data[32:], 0, 0)
    if deleted_id == 7:
        assert not graphics.placements and not graphics.images
    else:
        assert graphics.placements == {7: Placement(4, 5, 2, 3)}
        assert graphics.images[7].pixelColor(0, 0).name() == '#ff0000'
    # A later upload can reuse the same number.
    graphics.handle('a=T,f=100,i=7,c=2,r=3,m=0;' + data, 1, 2)
    assert graphics.placements == {7: Placement(1, 2, 2, 3)}


def test_attachment_keys_keep_correct_preview_after_repaste(terminal, tmp_path):
    from unittest.mock import Mock
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    terminal.resize(800, 540)
    terminal.show()
    QTest.qWait(180)
    backend = Mock(is_running=True)
    terminal._backend = backend
    send = terminal._process_output_text
    send('\x1b[?2004h')
    files = []
    colors = ['#ab3211', '#125878', '#55c337']
    for index, color in enumerate(colors):
        image = QImage(60, 60, QImage.Format.Format_RGB32)
        image.fill(QColor(color))
        path = str(tmp_path / f'tile{index}.png')
        assert image.save(path)
        files.append(path)

    def check(expected):
        y, height = terminal._row_tile(2, 3)
        for _ in range(100):
            frame = terminal.grab().toImage()
            ratio = frame.devicePixelRatio()
            actual = []
            for i in range(len(expected)):
                x, width = terminal._col_tile(2 + i * 7, 6)
                actual.append(frame.pixelColor(int((x + width / 2) * ratio),
                                               int((y + height / 2) * ratio)).name())
            if actual == expected:
                return
            QTest.qWait(20)
        assert actual == expected

    try:
        terminal._paste_file_paths(files)
        send('\x1b[3;3H[Image [Image [Image\x1b[4;3H#1]    #2]    #3]'
             '\x1b[7;1H› [Image #1] [Image #2] [Image #3] ')
        check(colors)
        QTest.keyClick(terminal, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        backend.write.assert_called_with(b'\n')
        send('\x1b[8;3H')
        check(colors)
        send('\x1b[7;3H')
        for _ in range(3):
            QTest.keyClick(terminal, Qt.Key.Key_Delete)
        send('\x1b[2J\x1b[3;3H[Image\x1b[4;3H#1]\x1b[7;1H›  [Image #1] ')
        check(colors[2:])
        for _ in range(2):
            QTest.keyClick(terminal, Qt.Key.Key_Backspace)
        terminal._paste_file_paths(files[:1])
        send('\x1b[7;1H›  [Image #1] ')
        check(colors[:1])
    finally:
        terminal._backend = None
