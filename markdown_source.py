"""Source positions for Markdown operations. Columns here are Python offsets."""
from dataclasses import dataclass
import re

TASK = re.compile(r'^(?:[ \t]*>[ \t]?)*[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]+\[([xX ])\](?=[ \t]|$)')
_FENCE = re.compile(r'^(?:[ \t]*>[ \t]?)* {0,3}(`{3,}|~{3,})')
_DEFINITION = re.compile(r'^ {0,3}\[([^\]]+)\]:[ \t]*')
_IMAGE = re.compile(r'`+|(?<!\\)!\[((?:\\.|[^\]\\])*)\]|<img\b[^>]*?\bsrc\s*=\s*([\x22\x27])(.*?)\2', re.I)


def prose(lines):
    marker = ''
    for number, line in enumerate(lines):
        fence = _FENCE.match(line)
        if marker:
            if fence and fence[1].startswith(marker) and not line[fence.end():].strip():
                marker = ''
        elif fence:
            marker = fence[1]
        else:
            yield number, line


@dataclass(frozen=True)
class Destination:
    line: int
    start: int
    end: int
    name: str


def _destination(number, text, start, definition=False):
    while start < len(text) and text[start].isspace():
        start += 1
    angle = text.startswith('<', start)
    start += int(angle)
    pos = start
    depth = 0
    while pos < len(text):
        char = text[pos]
        if char == '\\':
            pos += 2
            continue
        if angle:
            if char == '>':
                break
        elif char.isspace() or (char == ')' and not depth):
            break
        elif char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
        pos += 1
    if pos <= start or depth or (angle and pos >= len(text)):
        return
    tail = text[pos + int(angle):].lstrip()
    if not definition and not tail.startswith((')', '"', "'", '(')):
        return
    name = re.sub(r'\\([()<>\\])', r'\1', text[start:pos])
    return Destination(number, start, pos, name)


def _label(text):
    return ' '.join(text.casefold().split())


def images(lines):
    """Resolve inline, HTML and reference images in display order, ignoring examples."""
    definitions = {}
    pending = []
    for number, text in prose(lines):
        definition = _DEFINITION.match(text)
        if definition:
            dest = _destination(number, text, definition.end(), True)
            if dest:
                definitions.setdefault(_label(definition[1]), dest)
                continue
        pos = 0
        while match := _IMAGE.search(text, pos):
            pos = match.end()
            if match[0].startswith('`'):
                end = text.find(match[0], pos)
                if end >= 0:
                    pos = end + len(match[0])
            elif match[3] is not None:
                pending.append(Destination(number, match.start(3), match.end(3), match[3]))
            elif text.startswith('(', pos):
                dest = _destination(number, text, pos + 1)
                if dest:
                    pending.append(dest)
                    pos = dest.end
            else:
                label = match[1]
                if text.startswith('[', pos):
                    end = text.find(']', pos + 1)
                    if end != -1:
                        label = text[pos + 1:end] or label
                        pos = end + 1
                pending.append(_label(label))
    for item in pending:
        dest = definitions.get(item) if isinstance(item, str) else item
        if dest:
            yield dest


def swap_sections(lines, headings, line, direction):
    """Return (first, exclusive end, replacement, moved heading line) for siblings."""
    index = next((i for i, entry in enumerate(headings) if entry[0] == line), None)
    if index is None:
        return
    level = headings[index][1]
    siblings = [n for n, depth, _ in headings if depth <= level]
    depths = {n: depth for n, depth, _ in headings}
    i = siblings.index(line)
    j = i + direction
    if not 0 <= j < len(siblings) or depths[siblings[j]] != level:
        return
    start, middle = sorted((line, siblings[j]))
    end = (siblings + [len(lines)])[max(i, j) + 1]
    first, second = lines[start:middle], lines[middle:end]
    # Keep separators and the file's trailing newline at their original boundaries.
    def split_tail(section):
        i = len(section)
        while i and not section[i - 1].strip():
            i -= 1
        return section[:i], section[i:]
    a, gap = split_tail(first)
    b, tail = split_tail(second)
    return start, end, b + gap + a + tail, start if direction < 0 else start + len(b) + len(gap)


def cells(line):
    """Split on unescaped pipes outside inline code, retaining literal escapes."""
    parts = []
    start = 0
    for match in re.finditer(r'\\.|`+[^\n]*?`+|\|', line):
        if match[0] == '|':
            parts.append(line[start:match.start()].strip())
            start = match.end()
    if not parts:
        return []
    parts.append(line[start:].strip())
    if not parts[0]:
        parts.pop(0)
    if parts and not parts[-1]:
        parts.pop()
    return parts


def tables(lines):
    allowed = {n for n, text in prose(lines) if '|' in text and not text.startswith(('    ', '\t'))}
    n = 0
    while n + 1 < len(lines):
        if n in allowed and n + 1 in allowed:
            header, divider = cells(lines[n]), cells(lines[n + 1])
            if header and len(header) == len(divider) and all(re.fullmatch(':?-+:?', v) for v in divider):
                start = n
                rows = [header, divider]
                n += 2
                while n in allowed:
                    row = cells(lines[n])
                    if len(row) != len(header):
                        break
                    rows.append(row)
                    n += 1
                if n not in allowed:
                    yield start, rows
                continue
        n += 1


def format_table(rows, operation, row, col):
    from unicodedata import combining, east_asian_width

    def width(text):
        return sum(2 if east_asian_width(c) in 'WF' else 1 for c in text if not combining(c))

    rows = [r[:] for r in rows]
    if operation == 'insert_row':
        rows.insert(max(2, row + 1), [''] * len(rows[0]))
    elif operation == 'insert_col':
        for i, values in enumerate(rows):
            values.insert(col + 1, '---' if i == 1 else '')
    elif operation in ('align_left', 'align_center', 'align_right'):
        rows[1][col] = {'align_left': ':---', 'align_center': ':---:', 'align_right': '---:'}[operation]
    for j, spec in enumerate(rows[1]):
        left, right = ':' if spec.startswith(':') else '', ':' if spec.endswith(':') else ''
        size = max(3 + len(left + right), max(width(r[j]) for i, r in enumerate(rows) if i != 1))
        for i, values in enumerate(rows):
            if i == 1:
                values[j] = left + '-' * (size - len(left + right)) + right
            else:
                extra = size - width(values[j])
                before = extra // 2 if left and right else extra if right else 0
                values[j] = ' ' * before + values[j] + ' ' * (extra - before)
    return ['| ' + ' | '.join(r) + ' |' for r in rows]
