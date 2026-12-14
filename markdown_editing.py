"""Local Markdown editing operations. All cursor offsets are Qt UTF-16 offsets."""
import re

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QTextCursor, QKeySequence

from utils import utf16_length

_FORMAT_KEYS = {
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


def can_format(editor):
    if editor.isReadOnly():
        return False
    cursor = editor.textCursor()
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
    if not can_format(editor):
        return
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
            wrapper = '**' if name == 'bold' else '*'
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
