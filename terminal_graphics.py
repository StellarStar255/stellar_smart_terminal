"""Kitty graphics operations used by Codex's local PNG previews."""

import base64
import binascii
import re
from collections import OrderedDict
from dataclasses import dataclass

# Codex matches "kitty" in TERM_PROGRAM to select inline PNG transmission.
GRAPHICS_TERM_PROGRAM = 'StellarSmartTerminal-kitty'
_MAX_ENCODED_BYTES = 4 * 1024 * 1024
_MAX_PIXELS = 2 * 1024 * 1024
_MAX_CACHE_BYTES = 16 * 1024 * 1024
_MAX_IMAGES = 32


@dataclass(frozen=True)
class Placement:
    column: int
    row: int
    columns: int
    rows: int


class TerminalGraphics:
    """Bounded PNG data and placements owned by one terminal screen."""

    def __init__(self):
        self.images = OrderedDict()
        self.placements = {}
        self._transfer = None
        self._cache_bytes = 0

    def clear(self):
        self.clear_placements()
        self.images.clear()
        self._cache_bytes = 0

    def clear_placements(self, *, keep_transfer=False):
        self.placements.clear()
        if not keep_transfer:
            self._transfer = None

    def handle(self, command, column, row):
        controls, separator, payload = command.partition(';')
        if not separator:
            return
        fields = dict(field.split('=', 1) for field in controls.split(',') if '=' in field)
        action = fields.get('a')
        if action == 'd':
            self._delete(fields)
        elif action == 'p':
            self._place(fields, column, row)
        elif action == 'T' and fields.get('t', 'd') == 'd' and fields.get('f') == '100':
            self._transfer = (fields, column, row, bytearray())
            self._receive(fields, payload)
        # Codex can repeat the Kitty quiet flag on each PNG continuation.
        elif (fields.keys() <= {'m', 'q'} and fields.get('m') in ('0', '1')
              and fields.get('q', '0') in ('0', '1', '2')):
            self._receive(fields, payload)
        else:
            self._transfer = None

    def _receive(self, fields, payload):
        if self._transfer is None:
            return
        initial, column, row, encoded = self._transfer
        if len(encoded) + len(payload) > _MAX_ENCODED_BYTES or not payload.isascii():
            self._transfer = None
            return
        encoded.extend(payload.encode('ascii'))
        if fields.get('m') == '1':
            return
        self._transfer = None
        image_id = self._number(initial, 'i')
        if not image_id or not encoded:
            return
        image = self._decode_png(encoded)
        if image is None:
            return
        self._remove_image(image_id)
        self.images[image_id] = image
        self._cache_bytes += image.sizeInBytes()
        while len(self.images) > _MAX_IMAGES or self._cache_bytes > _MAX_CACHE_BYTES:
            self._remove_image(next(iter(self.images)))
        self._place(initial, column, row)

    @staticmethod
    def _decode_png(encoded):
        # Keep terminal_screen usable without importing Qt.
        from PyQt6.QtCore import QByteArray, QBuffer, QIODevice
        from PyQt6.QtGui import QImageReader

        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return None
        source = QBuffer()
        source.setData(QByteArray(data))
        source.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(source, b'png')
        size = reader.size()
        width, height = size.width(), size.height()
        if not (0 < width <= 4096 and 0 < height <= 4096 and width * height <= _MAX_PIXELS):
            return None
        image = reader.read()
        return None if image.isNull() else image

    def _place(self, fields, column, row):
        image_id = self._number(fields, 'i')
        columns = self._number(fields, 'c')
        rows = self._number(fields, 'r')
        if (fields.get('U') != '1' and image_id in self.images
                and 0 < columns <= 4096 and 0 < rows <= 4096):
            self.placements[image_id] = Placement(column, row, columns, rows)

    def _remove_image(self, image_id):
        image = self.images.pop(image_id, None)
        if image is not None:
            self._cache_bytes -= image.sizeInBytes()
        self.placements.pop(image_id, None)

    def _delete(self, fields):
        target = fields.get('d', 'a')
        image_id = self._number(fields, 'i')
        # A late continuation must not recreate a deleted placement.
        if target in ('i', 'I') and image_id and self._transfer is not None:
            initial = self._transfer[0]
            if self._number(initial, 'i') == image_id:
                self._transfer = None
        if target == 'I':
            self._remove_image(image_id)
        elif target == 'i':
            self.placements.pop(image_id, None)
        elif target == 'A':
            self.clear()
        elif target == 'a':
            self.clear_placements()

    @staticmethod
    def _number(fields, key):
        value = fields.get(key, '')
        return int(value) if value.isascii() and value.isdecimal() and len(value) <= 10 else 0


def read_paste_thumbnail(path):
    """Read only a file explicitly pasted by the user. Never use a path from PTY output."""
    from pathlib import Path
    from PyQt6.QtCore import Qt, QSize
    from PyQt6.QtGui import QImageReader

    source = Path(path)
    if not source.is_file() or source.stat().st_size > 64 * 1024 * 1024:
        return None
    reader = QImageReader(str(source))
    if bytes(reader.format()) not in (b'png', b'jpeg', b'webp', b'bmp', b'gif'):
        return None
    size = reader.size()
    if not size.isValid() or size.isEmpty() or size.width() * size.height() > 48 * 1024 * 1024:
        return None
    reader.setAutoTransform(True)
    reader.setScaledSize(size.scaled(QSize(192, 192), Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    return None if image.isNull() else image


_ATTACHMENT = re.compile(r'\[Image\s+#([1-9][0-9]?)\]')


def _row_text(screen, y):
    row = screen.buffer.get(y, {})
    # Preserve cell offsets, including the second cell of wide glyphs.
    return ''.join((row[x].data or ' ') if x in row else ' '
                   for x in range(min(screen.columns, max(row, default=-1) + 1)))


def paste_delete_targets(screen, entries, key, previous_edit):
    """Identify attachments before Codex renumbers the remaining labels."""
    y = screen.cursor.y
    # Codex can wrap between "[Image" and "#N]".
    before = _row_text(screen, y - 1) + ' ' if y else ''
    current = _row_text(screen, y)
    text = before + current + ' ' + _row_text(screen, y + 1)
    x = len(before) + screen.cursor.x
    matches = list(_ATTACHMENT.finditer(text))
    targets = []
    if key in (b'\x15', b'\x0b'):
        for match in matches:
            number = int(match[1])
            if number <= len(entries) and (
                    (key == b'\x15' and len(before) < match.end() <= x)
                    or (key == b'\x0b' and x <= match.start() < len(before) + len(current))):
                targets.append(entries[number - 1])
        return targets, None

    # Count repeated edits against the same unrefreshed row, whether the
    # backend receives them in one write or as individual key presses.
    forward = key.startswith(b'\x1b[3~')
    unit = b'\x1b[3~' if forward else key[:1]
    presses = len(key) // len(unit)
    signature = (unit, y, x, hash(text))
    if previous_edit and previous_edit[0] == signature:
        presses += previous_edit[1]
    edit = (signature, presses)
    for match in matches if forward else reversed(matches):
        if forward:
            if match.start() < x:
                continue
            gap = match.start() - x
            x = match.end()
        else:
            if match.end() > x:
                continue
            gap = x - match.end()
            if unit == b'\x17':  # Ctrl+W skips spaces and removes a word.
                gap = len(text[match.end():x].split())
            x = match.start()
        # Codex treats a whole attachment label as one editable unit.
        presses -= gap + 1
        if presses < 0:
            break
        number = int(match[1])
        if number <= len(entries):
            targets.append(entries[number - 1])
    return targets, edit


def paste_preview_slots(screen, entries):
    """Match wrapped attachment labels immediately above the live input only."""
    # The cursor can be anywhere in a multiline draft. Anchor the preview
    # search to the prompt and include attachment labels below the cursor.
    cursor = screen.cursor.y
    rows = {}
    for y in range(cursor, -1, -1):
        rows[y] = _row_text(screen, y)
        if rows[y].lstrip().startswith('›'):
            prompt = y
            break
    else:
        return
    for y in range(cursor + 1, screen.lines):
        rows[y] = _row_text(screen, y)
    composer = ' '.join(rows[y] for y in range(prompt, screen.lines))
    numbers = {int(m[1]) for m in _ATTACHMENT.finditer(composer)}
    # Reflow may temporarily clip any or all labels. Only retire seen
    # entries on an empty prompt or a confirmed edit, never on clipping.
    start = max(0, prompt - 10)
    for y in range(start, prompt):
        rows[y] = _row_text(screen, y)
    count = max(numbers, default=0)
    if (not count and cursor == prompt and rows[prompt].strip() == '›'
            and not any('[Image' in rows[y] for y in range(start, prompt))):
        entries[:] = [entry for entry in entries if not entry.seen]
    else:
        missing = sum(entry.seen for entry in entries) - count
        if missing > 0:
            removed = [entry for entry in entries if entry.deleting and entry.seen]
            for entry in removed[:missing]:
                entries.remove(entry)
    for number in numbers:
        if number <= len(entries):
            entries[number - 1].seen = True

    for y in range(start, prompt - 2):
        text = rows[y]
        x = text.find('[Image')
        while x >= 0:
            label = rows[y + 1][x:x + 6].strip()
            match = re.fullmatch(r'#([1-9][0-9]?)\]', label)
            if match:
                number = int(match[1])
                if number <= len(entries) and number in numbers:
                    yield number, Placement(x, y, 6, 3)
            x = text.find('[Image', x + 6)
