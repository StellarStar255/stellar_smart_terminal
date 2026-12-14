"""Source positions for Markdown operations. Columns here are Python offsets."""
from dataclasses import dataclass
import re

LIST = re.compile(
    r'(?P<indent>(?:[ \t]*>[ \t]?)*[ \t]*)'
    r'(?P<marker>[-+*]|(?P<number>[0-9]{1,9})[.)])(?P<space>[ \t]+)'
    r'(?P<task>\[[xX ]\](?:[ \t]+|$))?(?P<content>.*)'
)
FENCE_OPEN = re.compile(r'(?P<indent> {0,3})(?P<marker>`{3,}|~{3,})(?P<info>.*)')


TASK = re.compile(r'^(?:[ \t]*>[ \t]?)*[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]+\[([xX ])\](?=[ \t]|$)')
_FENCE = re.compile(r'^(?:[ \t]*>[ \t]?)* {0,3}(`{3,}|~{3,})')
_DEFINITION = re.compile(r'^ {0,3}\[([^\]]+)\]:[ \t]*')
IMAGE_TAG = re.compile(r'<img\b[^<>]*?>', re.I)
_IMAGE_ATTRIBUTE = re.compile(r"""\s([\w:-]+)\s*=\s*(["'])(.*?)\2""")
_LINK = re.compile(r'`+|(?<!\\)!?\[((?:\\.|[^\[\]\\])*)\]|' + IMAGE_TAG.pattern, re.I)


def image_attributes(tag):
    return {m[1].lower(): m for m in _IMAGE_ATTRIBUTE.finditer(tag)}


def is_fence(line):
    return bool(_FENCE.match(line))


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


def content_lines(lines):
    """Ignore indented examples, retaining indented continuations inside lists."""
    parents = []
    previous = -1
    for n, text in prose(lines):
        if n != previous + 1:
            parents.clear()
        previous = n
        if not text.strip():
            continue
        expanded = text.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip(' '))
        while parents and indent < parents[-1]:
            parents.pop()
        if indent >= (parents[-1] if parents else 0) + 4:
            continue
        if (match := LIST.fullmatch(expanded)) and '>' not in match['indent']:
            parents.append(match.end('space'))
        yield n, text


@dataclass(frozen=True)
class Destination:
    line: int
    start: int
    end: int
    name: str


def destination_end(text, start, angle=False, *, keep_fragment=False):
    """Find the destination boundary without consuming titles or outer delimiters."""
    pos = start
    depth = 0
    while pos < len(text):
        char = text[pos]
        if char == '\\':
            pos += 2
            continue
        if keep_fragment and char == '#' and not depth:
            break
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
    return min(pos, len(text)), depth


def _destination(number, text, start, definition=False):
    while start < len(text) and text[start].isspace():
        start += 1
    angle = text.startswith('<', start)
    start += int(angle)
    pos, depth = destination_end(text, start, angle)
    if pos <= start or depth or (angle and pos >= len(text)):
        return
    tail = text[pos + int(angle):].lstrip()
    if not definition and not tail.startswith((')', '"', "'", '(')):
        return
    name = re.sub(r'\\([()<>\\])', r'\1', text[start:pos])
    return Destination(number, start, pos, name)


def _label(text):
    return ' '.join(text.casefold().split())


@dataclass(frozen=True)
class Link:
    line: int
    start: int
    end: int
    image: bool
    destination: Destination
    reference: bool


def images(lines):
    for link in links(lines):
        if link.image:
            yield link.destination


def links(lines, *, unresolved=False, cancelled=None):
    definitions = {}
    pending = []
    for number, text in content_lines(lines):
        if cancelled and cancelled():
            return
        definition = _DEFINITION.match(text)
        if definition:
            dest = _destination(number, text, definition.end(), True)
            if dest:
                definitions.setdefault(_label(definition[1]), dest)
                continue
        pos = 0
        while match := _LINK.search(text, pos):
            pos = match.end()
            image = match[0].startswith(('!', '<'))
            if match[0].startswith('`'):
                end = text.find(match[0], pos)
                if end >= 0:
                    pos = end + len(match[0])
            elif match[0].startswith('<'):
                src = image_attributes(match[0]).get('src')
                if not src or not src[3]:
                    continue
                dest = Destination(number, match.start() + src.start(3), match.start() + src.end(3), src[3])
                pending.append((number, match.start(), pos, image, dest))
            elif text.startswith('(', pos):
                dest = _destination(number, text, pos + 1)
                if dest:
                    pos = dest.end
                    tail = re.match(r"""(?:>)?\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\([^)]*\))?\s*\)""", text[pos:])
                    if tail:
                        pos += tail.end()
                    pending.append((number, match.start(), pos, image, dest))
            else:
                label = match[1]
                if text.startswith('[', pos):
                    end = text.find(']', pos + 1)
                    if end != -1:
                        label = text[pos + 1:end] or label
                        pos = end + 1
                pending.append((number, match.start(), pos, image, _label(label)))
            # The destination wrapping a linked image is independent of its src.
            if image and match.start() and text[match.start() - 1] == '[' and text.startswith(']', pos):
                outer = match.start() - 1
                if text.startswith('](', pos):
                    target = _destination(number, text, pos + 2)
                    if target:
                        pending.append((number, outer, target.end, False, target))
                        pos = target.end
                elif text.startswith('][', pos):
                    end = text.find(']', pos + 2)
                    if end > pos + 2:
                        pending.append((number, outer, end + 1, False, _label(text[pos + 2:end])))
                        pos = end + 1
    for number, start, end, image, item in pending:
        reference = isinstance(item, str)
        dest = definitions.get(item) if reference else item
        if not dest and unresolved and reference and '][' in lines[number][start:end]:
            dest = Destination(number, start, end, lines[number][start:end])
        if dest:
            yield Link(number, start, end, image, dest, reference)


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


def cell_ranges(line):
    """Split on unescaped pipes outside inline code, retaining literal escapes."""
    parts = []
    start = 0
    for match in re.finditer(r'\\.|`+[^\n]*?`+|\|', line):
        if match[0] == '|':
            parts.append((start, match.start()))
            start = match.end()
    if not parts:
        return []
    parts.append((start, len(line)))
    if not line[:parts[0][1]].strip():
        parts.pop(0)
    if parts and not line[parts[-1][0]:].strip():
        parts.pop()
    return parts


def cells(line):
    return [line[a:b].strip() for a, b in cell_ranges(line)]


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
    if operation == 'delete_row' and row >= 2:
        rows.pop(row)
    elif operation in ('row_up', 'row_down'):
        target = row + (-1 if operation == 'row_up' else 1)
        if row >= 2 and 2 <= target < len(rows):
            rows.insert(target, rows.pop(row))
    elif operation == 'delete_col' and len(rows[0]) > 1:
        for values in rows:
            values.pop(col)
    elif operation in ('col_left', 'col_right'):
        target = col + (-1 if operation == 'col_left' else 1)
        if 0 <= target < len(rows[0]):
            for values in rows:
                values.insert(target, values.pop(col))
    elif operation == 'insert_row':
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


def reorder_section(lines, headings, origin, target, after):
    """Move a subtree among siblings. Preserve whitespace at section boundaries."""
    if origin == target or not (0 <= origin < len(headings) and 0 <= target < len(headings)):
        return
    level = headings[origin][1]
    lo, hi = sorted((origin, target))
    if headings[target][1] != level or any(h[1] < level for h in headings[lo:hi]):
        return

    def stop(i):
        return next((n for n, depth, _ in headings[i + 1:] if depth <= level), len(lines))

    start, end = headings[origin][0], stop(origin)
    destination = stop(target) if after else headings[target][0]
    if start <= destination <= end:
        return
    left, middle, right = sorted((start, end, destination))

    def split(a, b):
        pos = b
        while pos > a and not lines[pos - 1].strip():
            pos -= 1
        return lines[a:pos], lines[pos:b]

    first, gap = split(left, middle)
    second, tail = split(middle, right)
    return left, right, second + gap + first + tail, left if destination < start else left + len(second) + len(gap)


IMAGE_WIDTH = re.compile(r'\{width=(\d{1,5})px\}')


def resize_image(text, link, width):
    """Keep the original image and reference definition. Resize this invocation only."""
    original = text[link.start:link.end]
    if original.lower().startswith('<img'):
        if not original.endswith('>'):
            return
        tag = re.sub(r"""\s+(?:width|height)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", '', original, flags=re.I)
        if width:
            tag = re.sub(r'(?=/?>$)', f' width="{width}"', tag, count=1)
        return text[:link.start] + tag + text[link.end:]
    current = IMAGE_WIDTH.match(text, link.end)
    end = current.end() if current else link.end
    attribute = f'{{width={width}px}}' if width else ''
    return text[:link.end] + attribute + text[end:]


def source_headings(lines):
    """Collect ATX and Setext headings without rendering a hidden preview."""
    previous = ''
    prior = -1
    for index, line in prose(lines):
        if index != prior + 1:
            previous = ''
        prior = index
        heading = re.match(r'^ {0,3}(#{1,6})[ \t]+(.+)', line)
        if heading:
            yield index, len(heading[1]), re.sub(r'\s+#+\s*$', '', heading[2]).strip()
            previous = ''
        elif previous and re.fullmatch(r' {0,3}(=+|-+)\s*', line):
            yield index - 1, 1 if '=' in line else 2, previous
            previous = ''
        else:
            previous = line.strip() if not line.startswith(('    ', '\t')) else ''


def fenced_sections(lines):
    """Yield opener, exclusive body end and body, before Qt expands tabs."""
    marker = ''
    start = 0
    for index, line in enumerate(lines):
        if marker:
            stripped = line.lstrip(' ')
            if (len(line) - len(stripped) <= 3 and stripped.startswith(marker)
                    and not stripped.rstrip().strip(marker[0])):
                if index > start + 1:
                    yield start, index, lines[start + 1:index]
                marker = ''
        else:
            match = FENCE_OPEN.fullmatch(line)
            if match:
                start, marker = index, match["marker"]
    if marker:
        end = len(lines) - int(not lines[-1])
        if end > start + 1:
            yield start, end, lines[start + 1:end]


def md_github_slug(text: str) -> str:
    """GitHub 风格的标题锚点 slug：小写、去标点（保留字母数字/CJK/
    连字符/下划线）、每个空格换成一个连字符。"""
    t = text.strip().lower()
    t = re.sub(r'[^\w\- ]', '', t)
    return t.replace(' ', '-')

def unique_slugs(titles):
    used = set()
    counts = {}
    for title in titles:
        base = md_github_slug(title)
        n = counts.get(base, 0)
        slug = base if not n else f'{base}-{n}'
        while slug in used:
            n += 1
            slug = f'{base}-{n}'
        used.add(slug)
        counts[base] = n + 1
        yield slug

def heading_slugs(doc):
    headings = {}
    block = doc.begin()
    while block.isValid():
        if block.blockFormat().headingLevel():
            headings[block.blockNumber()] = block.text()
        block = block.next()
    return zip(unique_slugs(headings.values()), headings)
