"""Bounded, read-only views of an authorized terminal. Caller holds its screen lock."""
from dataclasses import dataclass
import secrets


def screen_colors(term, text):
    """Compact UTF-16 ranges with desktop-resolved RGB. Never send cell contents."""
    screen = term.screen
    resolve = getattr(term, "_get_char_color", None)
    if not resolve or not hasattr(screen, "columns"):
        return []
    runs = []
    offset = 0
    last_style = None
    for y, row in enumerate(text.split("\n")):
        cells = screen.buffer.get(y, {})
        # A two-item entry describes a full source row, even when rstrip()
        # removed all its text. Older readers only consume four-item runs.
        first = cells.get(0)
        if (first and first.bg != "default" and not first.reverse
                and all((c := cells.get(x)) is not None and not c.reverse and c.bg == first.bg
                        for x in range(1, screen.columns))):
            if len(runs) >= 1024:
                return runs
            runs.append([y, resolve(first.bg, is_bg=True).rgb() & 0xffffff])
            last_style = None
        remaining = len(row)
        for column in range(screen.columns):
            if not remaining:
                break
            cell = cells.get(column)
            if cell is None:
                offset += 1
                remaining -= 1
                continue
            data = cell.data[:remaining]
            if not data:
                continue
            remaining -= len(data)
            size = len(data) if data.isascii() else len(data.encode("utf-16-le")) // 2
            if cell.fg != "default" or cell.bg != "default" or cell.reverse:
                style = (cell.fg, cell.bg, cell.bold, cell.reverse)
                if style == last_style and runs[-1][0] + runs[-1][1] == offset:
                    runs[-1][1] += size
                else:
                    if len(runs) >= 1024:
                        return runs
                    last_style = style
                    fg = resolve(cell.fg, cell.bold).rgb() & 0xffffff if cell.fg != "default" else -1
                    bg = resolve(cell.bg, is_bg=True).rgb() & 0xffffff if cell.bg != "default" else -1
                    if cell.reverse:
                        fg, bg = (bg if bg >= 0 else 0x101216), (fg if fg >= 0 else 0xeeeeee)
                    runs.append([offset, size, fg, bg])
            offset += size
        offset += remaining + 1
    return runs


@dataclass
class PageCursor:
    token: str
    session: str
    end: int
    columns: int
    boundary: object


def scrollback_page(term, session, cursor):
    """Read backwards from the previous page, including the live screen once.

    The cumulative row coordinate survives deque eviction. Check the exact
    boundary object as well, so resize/reflow or cleared history cannot splice
    two unrelated pages together.
    """
    screen = term.screen
    if getattr(screen, "_in_alt_screen", False) or not hasattr(screen, "_total_history_lines"):
        return {"error": "alternate"}, None
    top = screen.history.top
    origin = screen._total_history_lines
    start = origin - len(top)
    if cursor is None:
        end = origin + screen.lines
    else:
        end = cursor.end
        if (session != cursor.session or cursor.columns != screen.columns
                or not start < end <= origin or top[end - start - 1] is not cursor.boundary):
            return {"error": "changed"}, None
    rows = []
    size = 0
    oldest = max(start, min(origin, end) - 120)
    for n in range(end - 1, oldest - 1, -1):
        line = top[n - start] if n < origin else screen.buffer.get(n - origin, {})
        text = "".join(cell.data if (cell := line.get(i)) is not None else " "
                       for i in range(screen.columns)).rstrip()
        size += len(text.encode("utf-8")) + 1
        if size > 96 * 1024:
            if not rows or n >= origin:
                return {"error": "size"}, None
            break
        rows.append(text)
    first = end - len(rows)
    if first > origin:
        return {"error": "size"}, None
    marks = [pos - first for pos in getattr(term, "_command_marks", ()) if first <= pos < end]
    more = (PageCursor(secrets.token_hex(12), session, first, screen.columns, top[first - start - 1])
            if first > start else None)
    return {"rows": rows[::-1], "commands": marks, "before": more.token if more else ""}, more
