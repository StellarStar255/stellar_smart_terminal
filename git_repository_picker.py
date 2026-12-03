"""Workspace-local selection of independent Git worktrees."""
import os
from collections import deque
from threading import Event

from PyQt6.QtCore import QRunnable, QThreadPool, Qt, pyqtSignal
from PyQt6.QtWidgets import QSizePolicy

from git_manager import enclosing_worktree, worktree_git_dir
from i18n import t
from widgets import QuietPopupComboBox


class _RepositoryScan(QRunnable):
    def __init__(self, directory, cancelled, finished):
        super().__init__()
        self.directory = directory
        self.cancelled = cancelled
        self.finished = finished

    def run(self):
        # Breadth first so a large package cannot crowd out sibling repositories.
        pending = deque([(self.directory, 0)])
        remaining = 512
        roots = []
        while pending and not self.cancelled.is_set():
            directory, depth = pending.popleft()
            if worktree_git_dir(directory):
                roots.append(directory)
            if depth >= 3 or remaining <= 0:
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if self.cancelled.is_set():
                            return
                        if entry.name in {'.git', 'node_modules', '.venv', '__pycache__'}:
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append((entry.path, depth + 1))
                            remaining -= 1
                            if remaining == 0:
                                break
            except OSError:
                continue
        if not self.cancelled.is_set():
            try:
                self.finished.emit(self.cancelled, roots)
            except RuntimeError:
                pass  # Window was destroyed during discovery.


class GitRepositoryPicker(QuietPopupComboBox):
    choices_changed = pyqtSignal()
    repository_selected = pyqtSignal(str)
    scan_finished = pyqtSignal(object, list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.workspace = ''
        self.active_root = ''
        self._enclosing = ''
        self._choices = {}
        self._opened = {}
        self._roots = set()
        self._scan = None
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        self.apply_language()
        self.activated.connect(self._on_activated)
        self.scan_finished.connect(self._apply_scan)

    def apply_language(self):
        self.setAccessibleName(t('git.select_repository'))
        self.setPlaceholderText(t('git.select_repository'))
        self.setToolTip(self.active_root or self.placeholderText())

    def set_workspace(self, path, *, selected=None, rescan=False):
        workspace = os.path.realpath(path)
        changed = workspace != self.workspace
        self.workspace = workspace
        self._enclosing = enclosing_worktree(workspace)[0] or ''
        if selected:
            selected = os.path.realpath(selected)
        preferred = selected or self._choices.get(workspace) or (self.active_root if not changed else '')
        root = preferred if preferred and worktree_git_dir(preferred) else self._enclosing
        if selected and root == selected:
            self._choices[workspace] = selected
            self._opened.setdefault(workspace, set()).add(selected)
        if changed:
            self._roots.clear()
        self._display(root, refresh=True)
        if changed or rescan:
            self.rescan()

    def cancel_scan(self):
        if self._scan is not None:
            self._scan.set()
            self._scan = None

    def rescan(self):
        self.cancel_scan()
        self._scan = Event()
        QThreadPool.globalInstance().start(_RepositoryScan(self.workspace, self._scan, self.scan_finished))

    def _apply_scan(self, token, roots):
        if token is not self._scan:
            return
        self._roots = set(roots)
        self._enclosing = enclosing_worktree(self.workspace)[0] or ''
        root = self.active_root
        if not root or not worktree_git_dir(root):
            root = self._enclosing
            if not root and len(roots) == 1:
                root = roots[0]
        self._display(root, refresh=not root)

    def _on_activated(self, index):
        path = self.itemData(index)
        if path and worktree_git_dir(path):
            self._choices[self.workspace] = path
            if path != self.active_root:
                self.active_root = path
                self.setToolTip(path)
                self.repository_selected.emit(path)
        else:
            self.set_workspace(self.workspace, rescan=True)

    def _display(self, root, *, refresh=False):
        previous = self.active_root
        self.active_root = root
        opened = self._opened.get(self.workspace, set())
        opened.difference_update({path for path in opened if not worktree_git_dir(path)})
        roots = self._roots | opened | {r for r in (root, self._enclosing) if r}
        self.clear()
        for path in sorted(roots, key=lambda p: (p != self._enclosing, p.casefold(), p)):
            if path == self._enclosing:
                label = os.path.basename(path) or path
            elif path.startswith(os.path.join(self.workspace, '')):
                label = '.' + os.sep + os.path.relpath(path, self.workspace)
            else:
                label = path
            self.addItem(label, path)
            self.setItemData(self.count() - 1, path, Qt.ItemDataRole.ToolTipRole)
        self.setCurrentIndex(self.findData(root) if root else -1)
        self.setToolTip(root or self.placeholderText())
        self.choices_changed.emit()
        if refresh or previous != root:
            self.repository_selected.emit(root)
