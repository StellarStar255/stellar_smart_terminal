"""Transfer terminal cells as data. Never replay historical control sequences."""
import re
from functools import lru_cache

import pyte
from pyte.screens import Char, Margins, StaticDefaultDict

from terminal_screen import CompatibleHistoryScreen

FLAGS = ('_decckm', '_bracketed_paste', '_mouse_mode', '_focus_report',
         '_total_history_lines', '_last_drawn_char')
STRINGS = re.compile(r'\x1b(?:\]|P|_|\^).*?(?:\x07|\x1b\\)', re.S)


def new_screen(cols, rows):
    screen = CompatibleHistoryScreen(cols, rows, history=min(10000, 2097152 // max(cols, 1)))
    screen.set_mode(pyte.modes.LNM)
    stream = pyte.Stream(screen)
    stream.use_utf8 = False
    return screen, stream


def feed(screen, stream, text):
    stream.feed(STRINGS.sub('', text))
    screen.dirty.clear()


def snapshot(s):
    styles = {}
    def cell(c):
        attrs = c[1:9]
        return (c.data, styles.setdefault(attrs, len(styles)))

    def line(row):
        return [getattr(row, 'soft_wrapped', False), cell(row.default),
                [(x, *cell(c)) for x, c in row.items()]]

    def grid(buffer, cursor):
        return dict(rows=[line(buffer[y]) for y in range(s.lines)],
                    cursor=(cursor.x, cursor.y, cursor.hidden, cell(cursor.attrs)))

    history = []
    budget = 8 * 1024 * 1024
    for row in reversed(s.history.top):
        budget -= 32 + 20 * len(row)
        if budget < 0:
            break
        history.append(line(row))
    result = dict(size=(s.columns, s.lines), active=grid(s.buffer, s.cursor),
                  history=history[::-1], modes=list(s.mode), margins=s.margins,
                  mouse=list(s._active_mouse_modes), flags={k: getattr(s, k) for k in FLAGS})
    if s._in_alt_screen:
        result['main'] = grid(s._saved_main_buffer, s._saved_main_cursor or s.cursor)
    result['styles'] = list(styles)
    return result


def restore(data, cols, rows):
    s, stream = new_screen(*data['size'])

    # A snapshot repeats the same immutable glyph/style pairs across many
    # rows. Style indexes belong only to this snapshot, so keep reuse local.
    @lru_cache(maxsize=8192)
    def cell(value, index):
        return Char(value, *data['styles'][index])

    def line(item):
        wrapped, default, cells = item
        row = StaticDefaultDict(cell(*default))
        row.soft_wrapped = wrapped
        row.update((x, cell(value, index)) for x, value, index in cells)
        return row

    def grid(state):
        for y, item in enumerate(state['rows']):
            s.buffer[y] = line(item)
        s.cursor.x, s.cursor.y, s.cursor.hidden, attrs = state['cursor']
        s.cursor.attrs = cell(*attrs)

    s.history.top.extend(map(line, data['history']))
    if 'main' in data:
        grid(data['main'])
        s.set_mode(1049, private=True)
    grid(data['active'])
    s.mode = set(data['modes'])
    s.margins = Margins(*data['margins']) if data['margins'] else None
    s._active_mouse_modes = set(data['mouse'])
    for key in FLAGS:
        setattr(s, key, data['flags'][key])
    s.resize(lines=rows, columns=cols)
    return s, stream
