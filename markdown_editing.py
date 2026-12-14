"""Local Markdown editing operations. All cursor offsets are Qt UTF-16 offsets."""
import re

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QTextCursor, QKeySequence

from utils import utf16_length

_FORMAT_KEYS = {
    'strike': 'Ctrl+Shift+S',
    'task': 'Ctrl+Shift+L',
    'fence': 'Ctrl+Shift+J',
    'bold': 'Ctrl+B',
    'italic': 'Ctrl+I',
    'inline_code': 'Ctrl+Shift+C',
    'add_link': 'Ctrl+Shift+K',
}
_LIST = re.compile(
    r'(?P<indent>(?:[ \t]*>[ \t]?)*[ \t]*)'
    r'(?P<marker>[-+*]|(?P<number>[0-9]{1,9})[.)])(?P<space>[ \t]+)'
    r'(?P<task>\[[xX ]\](?:[ \t]+|$))?(?P<content>.*)'
)
_FENCE = re.compile(r'(?P<indent> {0,3})(?P<marker>`{3,}|~{3,})(?P<info>.*)')


def _inside_fence(block):
    # MarkdownHighlighter reserves positive states for open fences, including
    # when the inner language has its own multiline syntax state.
    return block.previous().userState() > 0


def continue_markdown(editor):
    cursor = editor.textCursor()
    block = cursor.block()
    if cursor.hasSelection() or not cursor.atBlockEnd() or _inside_fence(block):
        return False
    text = block.text()
    fence = _FENCE.fullmatch(text)
    if fence:
        marker, indent = fence['marker'], fence['indent']
        if marker[0] == '`' and '`' in fence['info']:
            return False
        closing = re.compile(r' {0,3}' + marker[0] + '{%d,}' % len(marker) + r'[ \t]*')
        following = block.next()
        while following.isValid():
            if closing.fullmatch(following.text()):
                return False  # normal newline before an existing closing fence
            following = following.next()
        cursor.beginEditBlock()
        cursor.insertText('\n' + indent + '\n' + indent + marker)
        cursor.movePosition(QTextCursor.MoveOperation.PreviousBlock)
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        cursor.endEditBlock()
        editor.setTextCursor(cursor)
        return True

    match = _LIST.fullmatch(text)
    if not match or re.fullmatch(r'\s*([*_-])(?:\s*\1){2,}\s*', text):
        return False
    prefix = match['indent']
    cursor.beginEditBlock()
    if not match['content'].strip():
        # End an empty item without creating a second empty paragraph.
        cursor.setPosition(block.position() + utf16_length(prefix),
                           QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
    else:
        marker = match['marker']
        if match['number']:
            digits = match['number']
            number = str(int(digits) + 1)
            if digits.startswith('0'):
                number = number.zfill(len(digits))
            marker = number + marker[-1]
        task = '[ ] ' if match['task'] else ''
        cursor.insertText('\n' + prefix + marker + match['space'] + task)
    cursor.endEditBlock()
    editor.setTextCursor(cursor)
    return True


def _blocks(cursor):
    doc = cursor.document()
    block = doc.findBlock(cursor.selectionStart())
    end = max(cursor.selectionStart(), cursor.selectionEnd() - 1)
    while block.isValid() and block.position() <= end:
        yield block
        block = block.next()


def _line_edit(editor, operation):
    cursor = editor.textCursor()
    blocks = list(_blocks(cursor))
    lines = [block.text() for block in blocks]
    start = blocks[0].position()
    selected = cursor.hasSelection()
    offset = cursor.position() - start
    if operation == 'fence':
        body = '\n'.join(lines)
        marker = '`' * max(3, 1 + max((len(m[0]) for m in re.finditer(r'`+', body)), default=0))
        replacement = marker + '\n' + body + '\n' + marker
        left = start + len(marker) + 1
        right = left + utf16_length(body)
    else:
        items = [_LIST.fullmatch(line) for line in lines]
        if operation == 'task':
            remove = any(items) and all(item and item['task'] for item, line in zip(items, lines)
                                        if line.strip())
            for i, (line, item) in enumerate(zip(lines, items)):
                if item:
                    prefix = item['indent'] + item['marker'] + item['space']
                    if remove or not item['task']:
                        lines[i] = prefix + ('' if remove else '[ ] ') + item['content']
                elif line.strip() or len(lines) == 1:
                    prefix = re.match(r'(?:[ \t]*>[ \t]?)*[ \t]*', line)[0]
                    lines[i] = prefix + '- [ ] ' + line[len(prefix):]
        else:
            if not all(items):
                return False
            # An ordered parent can have a wider marker than the sibling above.
            # The first space after each > belongs to the quote, not the list.
            def parts(item):
                prefix = item['indent']
                quote = re.match(r'(?:[ \t]*>[ \t]?)*', prefix)[0]
                return quote, prefix[len(quote):]

            quote, indent = parts(items[0])
            level = len(indent.expandtabs(4))
            width = min(2, level) if operation == 'outdent' else 2
            prev = blocks[0].previous()
            while prev.isValid():
                parent = _LIST.fullmatch(prev.text())
                if not parent:
                    break
                container, spaces = parts(parent)
                if container != quote:
                    break
                depth = len(spaces.expandtabs(4))
                if operation == 'outdent' and depth < level:
                    width = level - depth
                    break
                if operation == 'indent':
                    width = max(2, depth + len(parent['marker'] + parent['space']) - level)
                    break
                prev = prev.previous()
            if not width:
                return True
            for i, item in enumerate(items):
                prefix, spaces = parts(item)
                if operation == 'outdent':
                    spaces = ' ' * max(0, len(spaces.expandtabs(4)) - width)
                else:
                    spaces += ' ' * width
                lines[i] = prefix + spaces + lines[i][len(item['indent']):]
        replacement = '\n'.join(lines)
        left, right = start, start + utf16_length(replacement)
        if not selected:
            shift = utf16_length(lines[0]) - utf16_length(blocks[0].text())
            left = right = start + max(0, offset + shift)
    cursor.beginEditBlock()
    cursor.setPosition(start)
    cursor.setPosition(blocks[-1].position() + blocks[-1].length() - 1,
                       QTextCursor.MoveMode.KeepAnchor)
    cursor.insertText(replacement)
    cursor.endEditBlock()
    cursor.setPosition(left)
    cursor.setPosition(right, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    return True


def indent_list(editor, reverse):
    cursor = editor.textCursor()
    if editor.isReadOnly() or not _LIST.fullmatch(cursor.document().findBlock(
            cursor.selectionStart()).text()):
        return False
    if any(_inside_fence(b) or b.userState() > 0 for b in _blocks(cursor)):
        return False
    return _line_edit(editor, 'outdent' if reverse else 'indent')


def can_format(editor, name=None):
    if editor.isReadOnly():
        return False
    cursor = editor.textCursor()
    if name in ('task', 'fence'):
        return (name == 'task' or cursor.hasSelection()) and all(
            not _inside_fence(b) and b.userState() <= 0 for b in _blocks(cursor))
    return (cursor.hasSelection() and not _inside_fence(cursor.block())
            and cursor.block().userState() <= 0
            and cursor.document().findBlock(cursor.selectionStart())
            == cursor.document().findBlock(cursor.selectionEnd()))


def format_key(event):
    if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
        combination = QKeySequence(event.keyCombination())
        for name, shortcut in _FORMAT_KEYS.items():
            if QKeySequence(shortcut) == combination:
                return name
    return None


def format_actions():
    for name, shortcut in _FORMAT_KEYS.items():
        yield name, QKeySequence(shortcut).toString(QKeySequence.SequenceFormat.NativeText)


def format_selection(editor, name):
    if not can_format(editor, name):
        return
    if name in ('task', 'fence'):
        return _line_edit(editor, name)
    c = editor.textCursor()
    text = c.selectedText()
    start, end = c.selectionStart(), c.selectionEnd()
    if name == 'add_link':
        label = text.replace('\\', '\\\\').replace('[', '\\[').replace(']', '\\]')
        replacement = '[' + label + '](https://)'
        selected_start = start + utf16_length(label) + 3
        selected_end = selected_start + len('https://')
    else:
        if name == 'inline_code':
            width = 1 + max((len(m[0]) for m in re.finditer(r'`+', text)), default=0)
            wrapper = '`' * width
            pad = ' ' if text.startswith('`') or text.endswith('`') else ''
        else:
            wrapper = {'bold': '**', 'italic': '*', 'strike': '~~'}[name]
            pad = ''
        opening, closing = wrapper + pad, pad + wrapper
        around = QTextCursor(c)
        if (start >= len(opening) and end + len(closing) < c.document().characterCount()):
            around.setPosition(start - len(opening))
            around.setPosition(end + len(closing), QTextCursor.MoveMode.KeepAnchor)
        wrapped = around.selectedText() == opening + text + closing
        if wrapped and name == 'italic':
            # A single star inside **bold** is not an italic delimiter.
            doc = c.document()
            wrapped = not (doc.characterAt(start - 2) == '*' and doc.characterAt(end + 1) == '*'
                           and (doc.characterAt(start - 3) != '*' or doc.characterAt(end + 2) != '*'))
        if wrapped:
            c = around
            replacement = text
            selected_start = c.selectionStart()
        else:
            replacement = opening + text + closing
            selected_start = start + len(opening)
        selected_end = selected_start + utf16_length(text)
    c.beginEditBlock()
    c.insertText(replacement)
    c.endEditBlock()
    c.setPosition(selected_start)
    c.setPosition(selected_end, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(c)


def paste_link(editor, text):
    from PyQt6.QtCore import QUrl
    if not can_format(editor) or not re.fullmatch(r'https?://[^\s<>]+', text, re.I):
        return False
    url = QUrl(text)
    if not url.isValid() or not url.host():
        return False
    cursor = editor.textCursor()
    label = cursor.selectedText()
    if not label.strip() or re.match(r'https?://', label, re.I):
        return False
    block = cursor.block()
    start = cursor.selectionStart() - block.position()
    end = cursor.selectionEnd() - block.position()
    if '[' in block.text():
        from markdown_source import links
        for link in links(editor.toPlainText().split('\n')):
            if link.line != block.blockNumber() or not link.reference:
                continue
            left = utf16_length(block.text()[:link.start])
            right = utf16_length(block.text()[:link.end])
            if left < end and right > start:
                if link.image or start != left + 1 or not block.text()[link.start:].startswith('[' + label + ']'):
                    return False
                # Convert this use only. Other labels can share the definition.
                cursor.setPosition(block.position() + left)
                cursor.setPosition(block.position() + right, QTextCursor.MoveMode.KeepAnchor)
                break
    for match in re.finditer(r'`+.+?`+|!?\[[^\]]*\]\([^)]+\)', block.text()):
        if utf16_length(block.text()[:match.start()]) < end and utf16_length(block.text()[:match.end()]) > start:
            return False
    label = label.replace('\\', '\\\\').replace('[', '\\[').replace(']', '\\]')
    safe = text.replace('(', '%28').replace(')', '%29')
    cursor.insertText(f'[{label}]({safe})')
    return True


def replace_lines(editor, start, end, lines, focus=None):
    if editor.isReadOnly():
        return
    doc = editor.document()
    first = doc.findBlockByNumber(start)
    last = doc.findBlockByNumber(end - 1)
    if not first.isValid() or not last.isValid():
        return
    cursor = QTextCursor(first)
    cursor.setPosition(last.position() + last.length() - 1, QTextCursor.MoveMode.KeepAnchor)
    cursor.beginEditBlock()
    cursor.insertText('\n'.join(lines))
    cursor.endEditBlock()
    if focus is not None:
        editor.setTextCursor(QTextCursor(doc.findBlockByNumber(focus)))


def renumber(editor):
    """Renumber siblings, preserving the first number, nested items and delimiters."""
    cursor = editor.textCursor()
    start = cursor.document().findBlock(cursor.selectionStart())
    item = _LIST.fullmatch(start.text())
    if editor.isReadOnly() or not item or not item['number'] or _inside_fence(start):
        return
    prefix = item['indent']
    delimiter = item['marker'][-1]
    block = start
    if not cursor.hasSelection():
        while block.previous().isValid():
            prev = block.previous()
            match = _LIST.fullmatch(prev.text())
            if _inside_fence(prev) or not match or not match['indent'].startswith(prefix):
                break
            if match['indent'] == prefix:
                if match['marker'][-1] != delimiter:
                    break
                start = prev
            block = prev
    current = start
    number = None
    edits = []
    while current.isValid() and (not cursor.hasSelection() or current.position() < cursor.selectionEnd()):
        match = _LIST.fullmatch(current.text())
        if _inside_fence(current) or not match or not match['indent'].startswith(prefix):
            break
        if match['indent'] == prefix:
            if match['marker'][-1] != delimiter:
                break
            digits = match['number']
            number = int(digits) if number is None else number + 1
            replacement = str(number).zfill(len(digits) if digits.startswith('0') else 1)
            if digits != replacement:
                edits.append((current.position() + utf16_length(prefix), len(digits), replacement))
        current = current.next()
    if edits:
        change = QTextCursor(editor.document())
        change.beginEditBlock()
        for pos, length, value in reversed(edits):
            change.setPosition(pos)
            change.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
            change.insertText(value)
        change.endEditBlock()


def task_lines(lines):
    """Let the preview parser distinguish nested tasks from indented examples."""
    from PyQt6.QtGui import QTextDocument
    from markdown_source import TASK, prose

    marked = list(lines)
    prefix = 'mdTaskLine'
    while any(prefix in line for line in lines):
        prefix += 'X'
    for n, line in prose(lines):
        match = TASK.match(line)
        if match:
            marked[n] = line[:match.end()] + f' {prefix}{n}X ' + line[match.end():]
    doc = QTextDocument()
    doc.setLayoutEnabled(False)
    doc.setMarkdown('\n'.join(marked), QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                    | QTextDocument.MarkdownFeature.MarkdownNoHTML)
    result = []
    block = doc.begin()
    while block.isValid():
        if block.textList() and block.blockFormat().marker().value:
            match = re.match(prefix + r'(\d+)X', block.text())
            if match:
                result.append(int(match[1]))
        block = block.next()
    return result


def paste_table(editor, text, *, probe=False, literal=False):
    import csv
    import io
    from markdown_source import format_table
    cursor = editor.textCursor()
    if ('\t' not in text or cursor.hasSelection() or cursor.block().text().strip()
            or _inside_fence(cursor.block()) or len(text) > 1_000_000):
        return False
    try:
        rows = list(csv.reader(io.StringIO(text, newline=''), dialect='excel-tab', strict=True))
    except csv.Error:
        return False
    if (len(rows) < 2 or not 2 <= len(rows[0]) <= 128 or not rows[0][0].strip()
            or any(len(row) != len(rows[0]) for row in rows)):
        return False
    def escape(cell):
        text = ' '.join(cell.splitlines())
        if literal:
            # Keep the source legible and prevent automatic links and markup.
            return ''.join(f'&#{ord(c)};' if c in '*_~[]<>|&\\!:#' or c == chr(96)
                           else c for c in text)
        return text.replace('\\', '\\\\').replace('|', '\\|')
    rows = [[escape(cell) for cell in row] for row in rows]
    rows.insert(1, ['---'] * len(rows[0]))
    # Cap the cost of padding sparse, very wide clipboard data.
    if len(rows) * sum(max(map(len, column)) + 4 for column in zip(*rows)) > 2_000_000:
        return False
    if probe:
        return True
    cursor.select(QTextCursor.SelectionType.LineUnderCursor)
    cursor.insertText('\n'.join(format_table(rows, 'format_table', 0, 0)) + '\n')
    return True


def source_index(editor):
    """Keep source data on the owning editor and invalidate on document swaps or edits."""
    from markdown_source import content_lines
    doc = editor.document()
    cache = getattr(editor, '_markdown_index', None)
    if cache is None or cache[0] is not doc or cache[1] != doc.revision():
        lines = editor.toPlainText().split('\n')
        cache = editor._markdown_index = (doc, doc.revision(), lines, {n for n, _ in content_lines(lines)}, {})
    return cache[2:]


def list_changes(editor, cursor):
    """Move whole sibling items including continuations. Keep numbers at their positions."""
    from markdown_source import TASK
    blocks = list(_blocks(cursor))
    first, last = blocks[0].blockNumber(), blocks[-1].blockNumber()
    match = _LIST.fullmatch(blocks[0].text())
    if not match or any(_inside_fence(b) or b.userState() > 0 for b in blocks):
        return {}
    lines, allowed, _ = source_index(editor)
    if first not in allowed:
        return {}
    changes = {}
    tasks = [(n, m.start(1)) for n in range(first, last + 1)
             if n in allowed and (m := TASK.match(lines[n]))]
    for op, value in [('check_tasks', 'x'), ('uncheck_tasks', ' ')]:
        updated = lines[first:last + 1]
        for n, offset in tasks:
            updated[n - first] = lines[n][:offset] + value + lines[n][offset + 1:]
        if updated != lines[first:last + 1]:
            changes[op] = first, last + 1, updated, first, last + 1

    indent = match['indent']
    def depth(n):
        if not 0 <= n < len(lines) or not lines[n].startswith(indent):
            return -1
        item = _LIST.fullmatch(lines[n])
        if item and item['indent'] == indent:
            return 0 if n in allowed and match['marker'][-1] == item['marker'][-1] else -1
        tail = lines[n][len(indent):]
        if not tail.strip():
            return 2
        if tail.startswith((' ', '\t')):
            return 1
        # Markdown also permits unindented paragraph continuations.
        if (not indent and not item and n and lines[n - 1].strip() and n in allowed
                and not re.match(r'(?:#|>|[-=*_]{3,}|\|)', tail)):
            return 1
        return -1

    def move(start, middle, stop, op):
        split = middle
        while split > start and not lines[split - 1].strip():
            split -= 1
        moved = lines[middle:stop] + lines[split:middle] + lines[start:split]
        if match['number']:
            numbers = iter(_LIST.fullmatch(lines[n])['number'] for n in range(start, stop) if depth(n) == 0)
            delta = 0
            for i, text in enumerate(moved):
                m = _LIST.fullmatch(text)
                if m and m['indent'] == indent:
                    number = next(numbers)
                    delta = len(number) - len(m['number'])
                    moved[i] = indent + number + text[m.end('number'):]
                elif delta and text.startswith(indent + ' '):
                    moved[i] = indent + ' ' * max(0, delta) + text[len(indent) + max(0, -delta):]
        dest, size = (start, stop - middle) if op == 'up' else (start + stop - split, split - start)
        changes[op] = start, stop, moved, dest, dest + size

    def item_end(n):
        while depth(n) > 0:
            n += 1
        while n > 0 and not lines[n - 1].strip():
            n -= 1
        return n

    if any(depth(n) < 0 for n in range(first, last + 1)):
        return changes
    end = item_end(last + 1)
    previous = first - 1
    while depth(previous) > 0:
        previous -= 1
    if depth(previous) == 0:
        move(previous, first, end, 'up')
    following = end
    while depth(following) == 2:
        following += 1
    if depth(following) == 0:
        move(first, following, item_end(following + 1), 'down')
    return changes


def apply_list_change(editor, change, revision):
    doc = editor.document()
    if editor.isReadOnly() or revision != doc.revision():
        return
    first, end, replacement, start, stop = change
    replace_lines(editor, first, end, replacement)
    cursor = QTextCursor(doc.findBlockByNumber(start))
    last = doc.findBlockByNumber(stop - 1)
    cursor.setPosition(last.position() + last.length() - 1, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)


def source_tables(editor):
    from markdown_source import tables
    lines, _, cache = source_index(editor)
    if 'tables' not in cache:
        cache['tables'] = list(tables(lines))
    return cache['tables']


def table_tab(editor, reverse):
    from markdown_source import cell_ranges
    cursor = editor.textCursor()
    block = cursor.block()
    if ('|' not in block.text() or _inside_fence(block) or editor.isReadOnly()
            or cursor.selectionStart() < block.position() or cursor.selectionEnd() >= block.position() + block.length()):
        return False
    for first, rows in source_tables(editor):
        row = block.blockNumber() - first
        if not 0 <= row < len(rows):
            continue
        ranges = cell_ranges(block.text())
        column = next((i for i, (_, end) in enumerate(ranges)
                       if cursor.positionInBlock() <= utf16_length(block.text()[:end])), len(ranges) - 1)
        if row == 1:
            row, column = (0, len(ranges) - 1) if reverse else (2, 0)
        elif reverse:
            column -= 1
            if column < 0:
                if not row:
                    return True
                row, column = (0 if row == 2 else row - 1), len(ranges) - 1
        else:
            column += 1
            if column == len(ranges):
                row, column = (2 if not row else row + 1), 0
        if row == len(rows):
            cursor = QTextCursor(editor.document().findBlockByNumber(first + row - 1))
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
            cursor.insertText('\n|' + '   |' * len(ranges))
        target = editor.document().findBlockByNumber(first + row)
        line = target.text()
        start, end = cell_ranges(line)[column]
        cell = line[start:end]
        start += len(cell) - len(cell.lstrip()) if cell.strip() else min(1, len(cell))
        cursor = QTextCursor(target)
        cursor.setPosition(target.position() + utf16_length(line[:start]))
        cursor.setPosition(cursor.position() + utf16_length(cell.strip()), QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        return True
    return False


def paste_plain(editor, text):
    if not editor.isReadOnly():
        editor.insertPlainText(text.replace('\r\n', '\n').replace('\r', '\n')
                               .replace('\u2028', '\n').replace('\u2029', '\n'))


def link_prefix(editor):
    cursor = editor.textCursor()
    if cursor.hasSelection() or editor.isReadOnly() or _inside_fence(cursor.block()):
        return
    cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock, QTextCursor.MoveMode.KeepAnchor)
    match = re.search(r'\]\(([^()\s]*)$', cursor.selectedText())
    if match and cursor.selectedText()[:match.start()].count(chr(96)) % 2 == 0:
        return match[1]
