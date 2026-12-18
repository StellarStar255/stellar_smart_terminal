"""Incremental terminal updates with a pinned footer, as emitted by tmux."""
import pyte
import pytest

from terminal_screen import CompatibleHistoryScreen


def grid():
    screen = CompatibleHistoryScreen(20, 7, history=10)
    stream = pyte.Stream(screen)
    stream.feed("shell\x1b[?1049h")
    stream.feed("标题\r\n旧书\r\n目录\r\n甲\r\n乙\r\n丁\r\n状态")
    return screen, stream


def rows(screen):
    return [line.rstrip() for line in screen.display]


def test_tmux_scroll_then_partial_repaint():
    screen, stream = grid()
    # Scroll first, then repaint only the changed cells. Without SU the
    # old 甲 survives directly above the newly drawn 甲.
    for ch in "\x1b[2;6r\x1b[2;1H\x1b[2S\x1b[5;1H甲\x1b[6;1H> 新书":
        stream.feed(ch)
    assert rows(screen) == ["标题", "甲", "乙", "丁", "甲", "> 新书", "状态"]
    assert not screen.history.top and not screen._total_history_lines
    stream.feed("\x1b[?1049l")
    assert rows(screen) == ["shell"] + [""] * 6


@pytest.mark.parametrize("control, expected", [
    ("S", ["目录", "甲", "乙", "丁", ""]),
    ("0T", ["", "旧书", "目录", "甲", "乙"]),
    ("2T", ["", "", "旧书", "目录", "甲"]),
    ("9999S", [""] * 5),
    ("9999T", [""] * 5),
    ("?1;1;0S", ["旧书", "目录", "甲", "乙", "丁"]),
    ("1;2;3;4;5T", ["旧书", "目录", "甲", "乙", "丁"]),
])
def test_scroll_preserves_cursor_and_margins(control, expected):
    screen, stream = grid()
    stream.feed("\x1b[2;6r\x1b[7;4H\x1b[" + control)
    assert rows(screen) == ["标题", *expected, "状态"]
    assert (screen.cursor.y, screen.cursor.x) == (6, 3)
    assert not screen.history.bottom


def test_main_screen_scroll_history_and_sparse_blanks():
    screen = CompatibleHistoryScreen(8, 5, history=3)
    stream = pyte.Stream(screen)
    stream.feed("one\r\ntwo\x1b[4;1Hfour\x1b[2S")
    assert rows(screen) == ["", "four", "", "", ""]
    assert screen._total_history_lines == len(screen.history.top) == 2
    assert [line[0].data for line in screen.history.top] == ["o", "t"]
