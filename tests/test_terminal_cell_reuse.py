"""Check optimized drawing against the original pyte fallback after every write."""
import random

import pyte
import pytest

from terminal_screen import CompatibleHistoryScreen, _ascii_cells, _glyph_cell


class ReferenceScreen(CompatibleHistoryScreen):
    def _write_run(self, data):
        return False


def snapshot(screen):
    def row(line):
        return line.default, dict(line), getattr(line, 'soft_wrapped', False)

    return (screen.cursor.x, screen.cursor.y, screen.cursor.attrs, set(screen.dirty),
            [row(line) for line in screen.history.top],
            {y: row(line) for y, line in screen.buffer.items()})


@pytest.mark.parametrize('columns', [1, 2, 7, 41])
def test_draw_matches_pyte_across_modes_and_wraps(columns):
    screens = [cls(columns, 6, history=12) for cls in (CompatibleHistoryScreen, ReferenceScreen)]
    streams = [pyte.Stream(screen) for screen in screens]
    rng = random.Random(817)
    tokens = ['A', ' blue ' * 9, '雨天', '🍎', 'x\u0301', '☀️', '\r\n',
              '\x1b[33m', '\x1b[0m', '\x1b[2K', '\x1b[H', '\x1b[3;2H',
              '\x1b[?7l', '\x1b[?7h', '\x1b[4h', '\x1b[4l', '\x1b[1m',
              '\x1b[?1049h', '\x1b[?1049l', '\x1b[2;5r', '\x1b[r']
    for token in ['abc' * 35, '中文 text', '🚀', *rng.choices(tokens, k=400)]:
        for screen, stream in zip(screens, streams):
            screen.dirty.clear()
            stream.feed(token)
        assert snapshot(screens[0]) == snapshot(screens[1]), repr(token)


def test_styled_cells_shared_without_losing_links_or_combining_marks():
    screen = CompatibleHistoryScreen(30, 4, history=10)
    stream = pyte.Stream(screen)
    stream.feed('\x1b[32maa字字')
    row = screen.buffer[0]
    assert row[0] is row[1]
    assert row[2] is row[4] and row[3] is row[5]
    stream.feed('aa\u0301')
    assert row[6].data == 'a' and row[7].data == 'á'
    screen.hyperlink = 'https://books.example.invalid/'
    stream.feed('a')
    assert row[8].hyperlink == screen.hyperlink
    assert not hasattr(row[0], 'hyperlink')


def test_unique_colours_do_not_grow_caches_indefinitely():
    screen = CompatibleHistoryScreen(80, 3, history=10)
    stream = pyte.Stream(screen)
    for i in range(300):
        stream.feed(f'\x1b[38;2;1;{i // 256};{i % 256}ma雨')
    assert _ascii_cells.cache_info().currsize <= 128
    assert _glyph_cell.cache_info().maxsize == 8192


def test_event_hooks_follow_the_receiver_after_copy_and_paging():
    from copy import copy

    screen = CompatibleHistoryScreen(16, 4, history=12)
    stream = pyte.Stream(screen)
    stream.feed("Birch\r\n" * 14)
    screen.prev_page()
    assert screen.cursor.hidden
    screen.draw("Oak")
    assert screen.history.position == screen.history.size
    assert not screen.cursor.hidden
    token = screen.phone_frame_token()
    other = copy(screen)
    other.select_graphic_rendition(32)
    assert other.phone_frame_token() is not token
    assert screen.phone_frame_token() is token


def test_history_rows_share_only_the_immutable_blank_for_their_video_mode():
    screen = CompatibleHistoryScreen(16, 3, history=5)
    stream = pyte.Stream(screen)
    stream.feed("fern\r\n" * 6)
    first, second = list(screen.history.top)[:2]
    assert first is not second and first.default is second.default
    assert first.default == screen.default_char
    stream.feed("\x1b[?5h\x1b[2J")
    assert screen._new_row().default == screen.default_char
    assert screen.default_char.reverse
    stream.feed("\x1b[?5l")
    assert screen._new_row().default == first.default
