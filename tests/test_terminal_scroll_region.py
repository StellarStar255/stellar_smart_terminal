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


def test_consecutive_deletes_move_sparse_blanks_over_old_rows():
    screen, stream = grid()
    # tmux can issue both deletes in one read. Inspecting display between
    # them would materialize the missing rows and mask the stale cell.
    stream.feed("\x1b[1;6r\x1b[5;1H\x1b[2M\x1b[4;3H\x1b[1M")
    assert rows(screen) == ["标题", "旧书", "目录", "", "", "", "状态"]
    assert (screen.cursor.y, screen.cursor.x) == (3, 0)
    stream.feed("\x1b[2;4H\x1b[2L")
    assert rows(screen) == ["标题", "", "", "旧书", "目录", "", "状态"]
    assert not screen.history.top


@pytest.mark.parametrize("command, row, col", [
    ("\x1b[4;3H\x1b[r", 1, 1),
    ("\x1b[4;3H\x1b[0;0r", 1, 1),
    ("\x1b[2;3H\x1b[A", 1, 3),
    ("\x1b[6;3H\x1b[B", 7, 3),
    ("\x1b[6;3H\x1b[5E", 7, 1),
    ("\x1b[2;3H\x1b[5F", 1, 1),
    ("\x1b[4;3H\x1b[9A", 3, 3),
    ("\x1b[4;3H\x1b[9B", 5, 3),
    ("\x1b[?6h\x1b[99;2H", 5, 2),
    ("\x1b[?6h\x1b[r\x1b[6d", 6, 1),
    ("\x1b[2;r\x1b[2;1H\x1b[9B", 7, 1),
])
def test_cursor_with_scrolling_margins(command, row, col):
    screen, stream = grid()
    stream.feed("\x1b[3;5r" + command)
    assert (screen.cursor.y, screen.cursor.x) == (row - 1, col - 1)


@pytest.mark.parametrize("action", ["\n\n", "\x1b[2S"])
def test_main_region_history_excludes_fixed_rows_and_line_edits(action):
    screen = CompatibleHistoryScreen(10, 5, history=5)
    stream = pyte.Stream(screen)
    stream.feed("H\r\nA\r\nB\r\nC\r\nF\x1b[2;4r\x1b[4;1H" + action)
    assert rows(screen) == ["H", "C", "", "", "F"]
    stream.feed("\x1b[2;1H\x1b[M\x1b[L\x1bM")
    assert [line[0].data for line in screen.history.top] == ["A", "B"]
    assert screen._total_history_lines == 2
    assert not screen.history.bottom


def test_alt_resize_drops_old_margins_and_clamps_cursor():
    screen, stream = grid()
    stream.feed("\x1b[3;6r\x1b[7;19H")
    screen.resize(4, 12)
    assert (screen.cursor.y, screen.cursor.x) == (3, 11)
    assert rows(screen) == ["甲", "乙", "丁", "状态"]
    stream.feed("\x1b[?1049l")
    assert rows(screen)[0] == "shell"


@pytest.mark.parametrize("mode", [47, 1047, 1049])
@pytest.mark.parametrize("newline", [False, True])
def test_split_pane_erase_preserves_column_and_restores_shell_mode(mode, newline):
    screen = CompatibleHistoryScreen(18, 5, history=5)
    if newline:
        screen.set_mode(pyte.modes.LNM)
    stream = pyte.Stream(screen)
    stream.feed(f"\x1b[?{mode}h")
    stream.feed("\r\n".join(f"左栏 {i}  │右栏 {i}" for i in range(5)))
    # tmux clears only the left pane with EL1 and bare line feeds.
    for ch in "\x1b[2;8H\x1b[1K\n\x1b[1K\n\x1b[1K":
        stream.feed(ch)
    assert rows(screen) == [
        "左栏 0  │右栏 0", "        │右栏 1", "        │右栏 2",
        "        │右栏 3", "左栏 4  │右栏 4",
    ]
    stream.feed("\x1b[20h\x1b[1;3H\n")
    assert screen.cursor.x == 0
    stream.feed(f"\x1b[?{mode}l\x1b[1;3H\n")
    assert screen.cursor.x == (0 if newline else 2)


def test_mixed_partial_updates_across_resizes():
    """Compare every burst with a dense list, without inspecting intermediate rows."""
    import random

    rng = random.Random(425)
    screen = CompatibleHistoryScreen(80, 24, history=10)
    screen.set_mode(pyte.modes.LNM)
    stream = pyte.Stream(screen)
    stream.feed("shell\x1b[?1049h")
    for height, width in [(24, 80), (12, 38), (32, 120), (17, 52)]:
        screen.resize(height, width)
        expected = [f"书架 A{i}" for i in range(height)]
        stream.feed("\x1b[r\x1b[H\x1b[2J" + "\r\n".join(expected))
        for frame in range(20):
            burst = []
            for step in range(16):
                top = rng.randrange(3)
                end = height - rng.randrange(1, 4)
                y = rng.randrange(top, end)
                op = rng.choice("STLM")
                count = rng.randint(1, 5)
                start = y if op in "LM" else top
                n = min(end - start, count)
                blanks = [""] * n
                if op in "SM":
                    expected[start:end] = expected[start+n:end] + blanks
                else:
                    expected[start:end] = blanks + expected[start:end-n]
                text = f"目录 B{frame}-{step}"
                expected[y] = text
                burst.append(f"\x1b[{top+1};{end}r\x1b[{y+1};1H\x1b[{count}{op}"
                             f"\x1b[{y+1};1H\x1b[K{text}")
            packet = "".join(burst)
            chunk = rng.choice([1, 7, len(packet)])
            for pos in range(0, len(packet), chunk):
                stream.feed(packet[pos:pos+chunk])
            assert rows(screen) == expected
    stream.feed("\x1b[r\x1b[?1049l")
    assert rows(screen) == ["shell"] + [""] * (height - 1)
    assert not screen.history.top and not screen.history.bottom
