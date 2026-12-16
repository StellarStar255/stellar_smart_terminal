"""Review local document images without following links out of the assets directory."""
import os
from pathlib import Path
from unicodedata import normalize
from urllib.parse import unquote

from PyQt6.QtCore import QFile, Qt, QUrl
from PyQt6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                             QPushButton, QVBoxLayout)
from message_box import MessageBox as QMessageBox

from i18n import t
from markdown_source import images


def local_paths(document, name):
    if not document or not name or name.startswith(('//', '\\\\')):
        return []
    url = QUrl(name)
    if url.authority() or (url.scheme() and not url.isLocalFile() and not os.path.isabs(name)):
        return []
    root = Path(document).absolute().parent
    decoded = url.toLocalFile() if url.isLocalFile() else url.path()
    return [root / part for part in dict.fromkeys((name, decoded))
            if part and '\x00' not in part and not part.startswith(('//', '\\\\'))]


def image_path(document, name):
    return next((str(p) for p in local_paths(document, name) if p.is_file()), '')


def review(path, text, buffers, extensions):
    root = Path(path).absolute().parent
    assets = root / 'assets'
    missing = [img.name for img in images(text.splitlines())
               if local_paths(path, img.name) and not image_path(path, img.name)]
    if assets.is_symlink() or not assets.is_dir() or os.path.realpath(assets) != os.path.join(os.path.realpath(root), 'assets'):
        return missing, {}
    candidates = {}
    for entry in assets.iterdir():
        if entry.suffix.lower() in extensions and not entry.is_symlink() and entry.is_file():
            stat = entry.stat()
            candidates[entry] = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)

    # Count both saved and unsaved references. Also protect names mentioned
    # in raw HTML, link definitions, escaped URLs or unsupported syntax.
    def protect(source):
        if not candidates:
            return
        raw = normalize('NFC', source + '\n' + unquote(source)).casefold().replace('\\', '')
        for candidate in list(candidates):
            if normalize('NFC', candidate.name).casefold() in raw:
                del candidates[candidate]
        if candidates:
            identities = set()
            for img in images(source.splitlines()):
                resolved = image_path(path, img.name)
                if resolved:
                    stat = os.stat(resolved)
                    identities.add((stat.st_dev, stat.st_ino))
            for candidate, info in list(candidates.items()):
                if info[:2] in identities:
                    del candidates[candidate]

    protect(text)
    for filename, source in buffers:
        if Path(filename).absolute().parent == root:
            protect(source)
    for sibling in root.iterdir():
        if not candidates:
            break
        if sibling.suffix.lower() not in ('.md', '.markdown', '.mdx', '.mdown'):
            continue
        if sibling.is_symlink() or not sibling.is_file() or sibling.stat().st_size > 8 * 1024 * 1024:
            raise OSError(str(sibling))
        protect(sibling.read_text(encoding='utf-8-sig'))
    return list(dict.fromkeys(missing)), candidates


class AssetReview(QDialog):
    def __init__(self, parent, scan):
        super().__init__(parent)
        self.scan = scan
        self.setWindowTitle(t('editor.assets'))
        self.resize(560, 430)
        layout = QVBoxLayout(self)
        self.missing = QListWidget()
        self.unused = QListWidget()
        for key, widget in [('editor.missing_image', self.missing), ('editor.unused_images', self.unused)]:
            layout.addWidget(QLabel(t(key)))
            layout.addWidget(widget)
        note = QLabel(t('editor.asset_scope'))
        note.setWordWrap(True)
        layout.addWidget(note)
        row = QHBoxLayout()
        layout.addLayout(row)
        row.addStretch()
        self.trash = QPushButton(t('editor.trash_images'))
        self.trash.setAutoDefault(False)
        self.trash.clicked.connect(self.remove_checked)
        row.addWidget(self.trash)
        close = QPushButton(t('common.close'))
        close.clicked.connect(self.reject)
        row.addWidget(close)
        self.unused.itemChanged.connect(self._update)
        self.refresh()

    def selected(self):
        return [path for i, path in enumerate(self.files)
                if self.unused.item(i).checkState() == Qt.CheckState.Checked]

    def _update(self):
        self.trash.setEnabled(bool(self.selected()))

    def refresh(self):
        self.trash.setEnabled(False)
        self.missing.clear()
        self.unused.clear()
        try:
            missing, self.files = self.scan()
        except (OSError, UnicodeError) as exc:
            self.files = {}
            self.unused.addItem(t('editor.read_error', error=str(exc)))
            return
        self.missing.addItems(missing)
        self.unused.blockSignals(True)
        for path in self.files:
            item = QListWidgetItem(path.name, self.unused)
            item.setToolTip(str(path))
            item.setCheckState(Qt.CheckState.Unchecked)
        self.unused.blockSignals(False)

    def remove_checked(self):
        paths = self.selected()
        if not paths:
            return
        question = t('editor.trash_images') + '?\n' + '\n'.join(p.name for p in paths)
        if QMessageBox.question(self, self.windowTitle(), question, QMessageBox.StandardButton.Yes |
                                QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            action=t("notice.trash"), danger=True) != QMessageBox.StandardButton.Yes:
            return
        try:
            _, current = self.scan()
            for path in paths:
                if current.get(path) != self.files[path] or path.is_symlink():
                    raise OSError(str(path))
                ok, _ = QFile.moveToTrash(str(path))
                if not ok:
                    raise OSError(str(path))
        except (OSError, UnicodeError) as exc:
            QMessageBox.warning(self, self.windowTitle(), t('editor.trash_failed', name=str(exc)))
        self.refresh()
