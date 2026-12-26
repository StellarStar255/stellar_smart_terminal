"""
Explorer 文件浏览器面板
提供类似 Cursor/VS Code 的文件浏览器功能
"""
import os
from datetime import datetime
from fnmatch import fnmatchcase
from html import escape
import posixpath
import sys
import re
import subprocess
import shutil
import tempfile
import unicodedata
import stat
import shlex
import threading
from collections import deque
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from i18n import t
from transfer_progress import ProgressText
from ssh_process_io import TransferCancelledError, TransferCancellation, check_transfer_cancelled, transfer_cancelled
from file_persistence import rename_new_entry, _replace_file, map_local_path
import explorer_clipboard
from explorer_clipboard import entry_version as _entry_version
import explorer_common
import explorer_resume
from explorer_operations import ExplorerOperations
import explorer_favorites
from utils import parse_search_tokens, name_matches_tokens, utf16_length
from app_logging import get_logger

logger = get_logger(__name__)
import app_config

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QTreeView, QMenu, QLineEdit,
    QAbstractItemView, QApplication, QStyledItemDelegate, QListWidgetItem,
    QStyle, QStyleOptionViewItem, QToolButton, QToolTip,
)
from message_box import MessageBox as QMessageBox, notify
from PyQt6.QtCore import (
    Qt, QDir, QFile, QFileInfo, QItemSelection, QItemSelectionModel, QModelIndex, QPersistentModelIndex, QPoint, pyqtSignal, QTimer, QEvent, QSize, QLibraryInfo, QVersionNumber, QSortFilterProxyModel,
)
from PyQt6.QtGui import (
    QFileSystemModel, QDrag, QDesktopServices, QCursor,
    QShortcut, QKeySequence, QColor, QBrush,
)
from PyQt6.QtCore import QUrl
from PyQt6 import sip  # 用于检查 C++ 对象是否已被删除


def _default_app_label():
    return f"{t('explorer.open_default')}\tShift + {t('explorer.double_click')}"


def _hidden_entry(directory, name):
    return name.startswith('.') or (
        sys.platform in ('darwin', 'win32')
        and QFileInfo(os.path.join(directory, name)).isHidden()
    )


class _LocalDropTreeView(explorer_common.DelayedRenameMixin, explorer_common.NewFolderShortcutMixin,
                         explorer_common.FileTreeMarksMixin, QTreeView):
    """支持把 file:// URL 拖入并复制到落点目录的本地文件树

    与 QFileSystemModel 默认的"移动"语义不同：这里所有外部 URL 都做 **复制**，
    这样跨窗口/跨远程往本地拖文件不会破坏源。
    """

    def __init__(self, panel):
        super().__init__()
        self._panel = panel
        self._init_file_marks()
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setAutoExpandDelay(700)
        self.setDragDropOverwriteMode(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QTreeView.DragDropMode.DragDrop)

        # Finder 风格：已选中的条目再次单击 → 延迟进入原地重命名
        self._pending_rename_index = None  # QPersistentModelIndex 或 None
        self._rename_timer = QTimer(self)
        self._rename_timer.setSingleShot(True)
        self._rename_timer.timeout.connect(self._fire_pending_rename)

    def _new_folder_from_selection(self):
        index = self.currentIndex()
        target = self._panel._current_path
        if index.isValid() and self.selectionModel().isSelected(index):
            path = self.model().filePath(index)
            target = path if os.path.isdir(path) else os.path.dirname(path)
        self._panel._new_folder(target)

    def _file_mark_entry(self, index):
        model = self._panel.model
        source = self.model().mapToSource(index)
        return model.fileName(source), model.isDir(source)

    def startDrag(self, supported_actions):
        indexes = self.selectionModel().selectedRows()
        if not indexes:
            return
        # Our drop handler owns the move. QAbstractItemView.startDrag can also
        # remove source rows after MoveAction, even for skipped items.
        drag = QDrag(self)
        drag.setMimeData(self.model().mimeData(indexes))
        rect = self.visualRect(indexes[0]).intersected(self.viewport().rect())
        if not rect.isEmpty():
            drag.setPixmap(self.viewport().grab(rect))
        drag.exec(supported_actions, Qt.DropAction.CopyAction)

    def _drop_action(self, event):
        copy_modifier = (Qt.KeyboardModifier.AltModifier if sys.platform == "darwin"
                         else Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        if event.source() is self and not event.modifiers() & copy_modifier:
            return Qt.DropAction.MoveAction
        return Qt.DropAction.CopyAction

    def _accept_url_drag(self, event):
        action = self._drop_action(event)
        if not event.possibleActions() & action:
            event.ignore()
            return
        event.setDropAction(action)
        event.accept()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            self._accept_url_drag(event)
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        super().dragMoveEvent(event)
        if event.mimeData().hasUrls():
            idx = self.indexAt(event.position().toPoint())
            if event.source() is self and idx.isValid() and not os.path.isdir(self.model().filePath(idx)):
                event.ignore()
                return
            self._accept_url_drag(event)

    def drawRow(self, painter, option, index):
        if not explorer_clipboard.is_cut_path(self._panel._proxy.filePath(index)):
            return super().drawRow(painter, option, index)
        painter.save()
        try:
            painter.setOpacity(0.5)
            super().drawRow(painter, option, index)
        finally:
            painter.restore()

    def _clipboard_changed(self):
        explorer_clipboard.check_cut_ownership()
        self.viewport().update()

    def keyPressEvent(self, event):
        if (event.matches(QKeySequence.StandardKey.Redo) or
                event.keyCombination() == QKeySequence("Ctrl+Shift+Z")[0]) and self._panel._redo_history:
            self._panel._redo_drop_move()
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.Undo) and self._panel._move_history:
            self._panel._undo_drop_move()
            event.accept()
            return
        key = event.key()
        mods = event.modifiers()

        if key == Qt.Key.Key_Escape and mods == Qt.KeyboardModifier.NoModifier and explorer_clipboard.is_cut():
            self._cancel_pending_rename()
            explorer_clipboard.clear()
            for widget in QApplication.allWidgets():
                if isinstance(widget, _LocalDropTreeView):
                    widget.viewport().update()
            event.accept()
            return

        # Delete 键 或 Cmd+Backspace（macOS Finder 风格）→ 删除选中（支持多选）
        # Qt 在 macOS 上把 Cmd 映射到 ControlModifier，因此跨平台都用 Control 判定。
        is_delete = (key == Qt.Key.Key_Delete) or (
            key == Qt.Key.Key_Backspace
            and bool(mods & Qt.KeyboardModifier.ControlModifier)
        )
        if is_delete:
            sel = self.selectionModel()
            if sel is not None:
                paths: list[str] = []
                seen = set()
                model = self.model()
                for idx in sel.selectedIndexes():
                    if idx.column() != 0:
                        continue
                    if idx == self.rootIndex():
                        continue
                    p = model.filePath(idx) if hasattr(model, "filePath") else None
                    if p and p not in seen:
                        seen.add(p)
                        paths.append(p)
                if paths:
                    self._cancel_pending_rename()
                    self._panel._delete_paths(paths)
                    event.accept()
                    return

        # 选中单个条目时，Enter / F2 进入原地重命名
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
            if self.state() == QAbstractItemView.State.EditingState:
                # Return from the line edit already queued its commit.
                event.accept()
                return
            sel = self.selectionModel()
            if sel is not None:
                rows = sel.selectedRows()
                if len(rows) > 1:
                    self._cancel_pending_rename()
                    event.accept()
                    return
                if len(rows) == 1:
                    idx = rows[0]
                    if idx.isValid() and idx != self.rootIndex():
                        self._cancel_pending_rename()
                        self.setCurrentIndex(idx)
                        # 延迟到下一个事件循环再进入编辑，不在 keyPressEvent 内同步 edit()。
                        # Linux 上同步开编辑器时，刚弹出的 QLineEdit 会被“同一次回车事件继续
                        # 派发/键释放”立刻提交关闭，表现为「文件夹/zip 等回车没反应」；macOS
                        # 恰好同步也能用。改为延迟对文件、文件夹、任意扩展名都一致生效。
                        self._pending_rename_index = QPersistentModelIndex(idx)
                        self._rename_timer.start(0)
                        event.accept()
                        return
        super().keyPressEvent(event)

    def _cancel_pending_rename(self):
        self._rename_timer.stop()
        self._pending_rename_index = None

    def _fire_pending_rename(self):
        pidx = self._pending_rename_index
        self._pending_rename_index = None
        if pidx is None:
            return
        idx = QModelIndex(pidx)
        if not idx.isValid() or idx == self.rootIndex():
            return
        sel = self.selectionModel()
        if sel is None or not sel.isSelected(idx) or len(sel.selectedRows()) != 1:
            return
        self.edit(idx)

    def mousePressEvent(self, event):
        # 只在左键、无修饰键、点中实际条目时考虑 Finder 式延迟重命名
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            idx = self.indexAt(event.position().toPoint())
            if idx.isValid() and idx.column() == 0 and idx != self.rootIndex():
                sel = self.selectionModel()
                was_only_selected = False
                if sel is not None:
                    selected_rows = {(i.row(), i.parent()) for i in sel.selectedIndexes() if i.column() == 0}
                    was_only_selected = (
                        sel.isSelected(idx) and len(selected_rows) == 1
                    )
                if was_only_selected:
                    # 该项在本次点击前已是唯一选中项 → 等待双击窗口结束后再进入重命名
                    self._pending_rename_index = QPersistentModelIndex(idx)
                    self._rename_timer.start(
                        QApplication.doubleClickInterval() + 80
                    )
                else:
                    self._cancel_pending_rename()
            else:
                self._cancel_pending_rename()
        else:
            self._cancel_pending_rename()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        # 双击 → 取消延迟重命名（让 doubleClicked 走打开文件的逻辑）
        self._cancel_pending_rename()
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        # 按住左键移动（可能是拖拽）→ 取消延迟重命名
        if (event.buttons() & Qt.MouseButton.LeftButton
                and self._pending_rename_index is not None):
            self._cancel_pending_rename()
        super().mouseMoveEvent(event)

    def dropEvent(self, event):
        urls = event.mimeData().urls() if event.mimeData().hasUrls() else []
        local_paths = [u.toLocalFile() for u in urls if u.isLocalFile() and u.toLocalFile()]
        if not local_paths:
            super().dropEvent(event)
            return
        # 找到落点目录
        idx = self.indexAt(event.position().toPoint())
        target_dir = None
        if idx.isValid():
            model = self.model()
            path = model.filePath(idx)
            if path:
                if os.path.isdir(path):
                    target_dir = path
                else:
                    if event.source() is self:
                        event.ignore()
                        return
                    target_dir = os.path.dirname(path)
        if not target_dir:
            target_dir = self._panel._current_path or os.path.expanduser("~")
        self._accept_url_drag(event)
        if not event.isAccepted():
            return
        if event.dropAction() == Qt.DropAction.MoveAction:
            self._panel._handle_drop_move(local_paths, target_dir)
        elif event.source() is self:
            self._panel._clipboard_paste_into(
                target_dir, items=[("local", p) for p in _outermost_paths(local_paths)])
        else:
            self._panel._handle_drop_copy(local_paths, target_dir)


class _RenameNameOnlyDelegate(QStyledItemDelegate):
    """原地重命名时只选中文件"基名"部分，避免误改扩展名。

    目录、无扩展名文件（含以点开头的隐藏文件）保持全选。
    用 singleShot(0) 推到事件队列末尾，绕开 Qt item-view 内部 show/focus
    之后偶尔会触发的 selectAll。"""

    def helpEvent(self, event, view, option, index):
        if event.type() != QEvent.Type.ToolTip or not index.isValid() or index.column() != 0:
            return super().helpEvent(event, view, option, index)
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.rect = view.visualRect(index)
        style = view.style()
        text_rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, view)
        margin = style.pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, opt, view) + 1
        text_rect.adjust(margin, 0, -margin, 0)
        visible = view.viewport().visibleRegion().boundingRect()
        if (text_rect.left() < visible.left() or
                opt.fontMetrics.horizontalAdvance(opt.text) > text_rect.intersected(visible).width()):
            name = " ".join(opt.text.splitlines())
            tip = f'<p style="white-space: pre; margin: 0">{escape(name)}</p>'
            QToolTip.showText(event.globalPos(), tip, view.viewport(), opt.rect.intersected(visible))
            return True
        QToolTip.hideText()
        event.ignore()
        return True

    def setEditorData(self, editor, index):
        super().setEditorData(editor, index)
        if not isinstance(editor, QLineEdit) or not index.isValid():
            return
        model = index.model()
        source = index
        if isinstance(model, QSortFilterProxyModel):
            source = model.mapToSource(index)
            model = model.sourceModel()
        text = editor.text()
        if not text or (isinstance(model, QFileSystemModel) and model.isDir(source)):
            return
        stem, ext = os.path.splitext(text)
        if not ext or not stem:
            return
        sel_len = utf16_length(stem)

        def _apply():
            try:
                editor.setSelection(0, sel_len)
            except RuntimeError:
                pass  # editor 已销毁

        QTimer.singleShot(0, _apply)


class FilteredFileSystemModel(QFileSystemModel):
    """The view paints a compact file-type or disclosure mark in its branch gutter."""

    hidden_color = QColor("#adb0bc")

    def __init__(self, parent=None):
        super().__init__(parent)
        # The view draws its own marks. Older Qt gatherers require a provider
        # and must keep their native, model-owned default.
        if QLibraryInfo.version() >= QVersionNumber(6, 8):
            self.setIconProvider(None)
        else:
            self.setOption(QFileSystemModel.Option.DontUseCustomDirectoryIcons, True)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DecorationRole and index.column() == 0:
            return None
        if role == Qt.ItemDataRole.ForegroundRole and self.fileName(index).startswith('.'):
            return QBrush(self.hidden_color)
        return super().data(index, role)


# 面包屑控件已挪到 explorer_common（本地/远程面板共用）；这里再导出，
# 保持既有 import 路径与测试可用
from explorer_common import _CrumbLabel, _BreadcrumbBar  # noqa: F401,E402
from git_widget import _make_git_tool_icon  # noqa: E402  —— 与远程面板同款矢量线条图标

class _DotFileProxy(QSortFilterProxyModel):
    """Filter hidden files and project exclusions within the displayed directory."""

    # 系统/工具产生的垃圾条目：跟"隐藏文件"是两回事 —— 用户开着"显示隐藏
    # 文件"是为了看 .gitignore、.env 这类真内容，不是为了看每个目录里的
    # .DS_Store。所以这份名单独立过滤。
    _JUNK_NAMES = frozenset({
        '.DS_Store', '.AppleDouble', '.LSOverride', '.Spotlight-V100',
        '.Trashes', '.fseventsd', '.DocumentRevisions-V100', '.TemporaryItems',
        'Thumbs.db', 'ehthumbs.db', 'desktop.ini', '__pycache__',
    })
    _JUNK_SUFFIXES = ('.pyc', '.pyo')

    @classmethod
    def is_junk(cls, name: str) -> bool:
        if name in cls._JUNK_NAMES:
            return True
        if name.startswith('._'):        # macOS AppleDouble 伴随文件
            return True
        return name.endswith(cls._JUNK_SUFFIXES)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.project_filters = ()
        self._hide_dot = False
        self._hide_junk = True

    def set_hide_dot_files(self, hide: bool):
        if self._hide_dot != hide:
            self._hide_dot = hide
            self.invalidateFilter()

    def set_hide_junk(self, hide: bool):
        if self._hide_junk != bool(hide):
            self._hide_junk = bool(hide)
            self.invalidateFilter()

    def lessThan(self, left, right):
        model = self.sourceModel()
        left_dir, right_dir = model.isDir(left), model.isDir(right)
        if left_dir != right_dir:
            return left_dir
        # QFileSystemModel already sorted siblings using the user's key/order.
        return left.row() < right.row()

    def filterAcceptsRow(self, source_row, source_parent):
        model = self.sourceModel()
        idx = model.index(source_row, 0, source_parent)
        name = model.fileName(idx)
        if any(fnmatchcase(name, pat) for pat in self.project_filters):
            if model.filePath(idx).startswith(model.rootPath().rstrip('/') + '/'):
                return False
        hidden = self._hide_dot and (name.startswith('.') or model.fileInfo(idx).isHidden())
        if hidden or (self._hide_junk and self.is_junk(name)):
            # Qt needs a proxy index for every ancestor of the displayed root.
            # Filtering one out sends the tree back to the top-level drive list.
            path = os.path.normcase(model.filePath(idx))
            root = os.path.normcase(model.rootPath())
            return root == path or root.startswith(path + os.sep)
        return True

    # --- 便捷方法：透明代理到 QFileSystemModel，自动做 index 映射 ---

    def filePath(self, proxy_index):
        return self.sourceModel().filePath(self.mapToSource(proxy_index))

    def fileName(self, proxy_index):
        return self.sourceModel().fileName(self.mapToSource(proxy_index))


_COPY_CHUNK = 1024 * 1024
_SIZE_SCAN_CAP = 50000     # 目录条目超过这个数就放弃精确统计（返回 0 = 未知）


def local_entry_size(path: str) -> int:
    """复制/移动前算总字节数，给进度条当分母；算不出（超大目录）返回 0。

    复制保留软链本身，统计时不追踪链接。
    """
    try:
        if os.path.islink(path):
            return 0
        if os.path.isdir(path):
            total = 0
            seen = 0
            for root, dirs, files in os.walk(path, followlinks=False):
                check_transfer_cancelled()
                for f in files:
                    if seen % 256 == 0:
                        check_transfer_cancelled()
                    fp = os.path.join(root, f)
                    if os.path.islink(fp):
                        continue
                    try:
                        total += os.path.getsize(fp)
                    except OSError:  # 尽力而为，失败不影响主流程
                        pass
                    seen += 1
                    if seen > _SIZE_SCAN_CAP:
                        return 0
            return total
        return os.path.getsize(path)
    except OSError:
        return 0


def _prepare_local_batch(items, versions, target, target_id, move, duplicate):
    """Scan once per batch, charging only copies to each destination volume."""
    sizes, required, folders = {}, {}, {}
    for path, dst in items:
        check_transfer_cancelled()
        version = versions.get(path)
        if not version or (move and version[0] == target_id[0]):
            continue
        folder = os.path.dirname(os.path.abspath(path)) if duplicate else target
        device = _directory_id(folder)[0] if duplicate else target_id[0]
        sizes[path] = local_entry_size(path)
        credit = explorer_resume.partial_bytes(os.path.abspath(path), dst, version)
        required[device] = required.get(device, 0) + max(0, sizes[path] - credit)
        folders[device] = folder
    _verify_directory(target, target_id)
    for device, size in required.items():
        free = shutil.disk_usage(folders[device]).free
        if size > free:
            raise OSError(t("transfer.space", path=folders[device], required=size, free=free))
    return sizes


def _directory_id(path):
    # Follow links to pin the actual directory, ignoring changes to its contents.
    info = os.stat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(path)
    return info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", None)


def _verify_directory(path, identity):
    if _directory_id(path) != identity:
        raise OSError(t("editor.file_changed_title") + " " + path)


def _outermost_paths(paths):
    unique = {os.path.normcase(os.path.abspath(p)): p for p in paths}
    return [p for key, p in unique.items()
            if not any(str(parent) in unique for parent in Path(key).parents)]


def _inside_directory(path, directory):
    # Compare directory identities too: a case-insensitive volume may accept
    # different spellings of the same path even when normcase is a no-op.
    parent = Path(path).resolve()
    folder = Path(directory).resolve()
    if parent.is_relative_to(folder):
        return True
    index = len(parent.parts) - len(folder.parts)
    return index >= 0 and os.path.samefile(parent.parents[index - 1] if index else parent, folder)


def _check_local_paths(src, dst, expected):
    source = os.lstat(src)
    if stat.S_ISDIR(source.st_mode) and _inside_directory(os.path.dirname(dst), src):
        raise OSError(t("explorer.move_inside"))
    if expected is not None:
        if os.path.samestat(source, os.lstat(dst)):
            raise shutil.SameFileError(src, dst)
        if stat.S_ISDIR(expected[2]) and _inside_directory(os.path.dirname(src), dst):
            raise OSError(t("explorer.copy_ancestor"))


class _LocalDestinations:
    """Reserve batch names before workers run, including keep-both suffixes."""

    def __init__(self, target, resolve, sources):
        self.sources = sources
        self.target = os.path.abspath(target)
        self.resolve = resolve
        # A drop can contain a source already in the target folder. Protect
        # that name even if the other folder's namesake is processed first.
        self.reserved = set()
        parents = {}
        for source in sources:
            parent, name = os.path.split(os.path.abspath(source))
            if parent not in parents:
                try:
                    parents[parent] = os.path.samefile(parent, self.target)
                except OSError:
                    parents[parent] = False  # plan() reports missing sources per row
            if parents[parent]:
                self.reserved.add(self._key(name))
        self.sticky = None
        self.cancelled = False

    @staticmethod
    def _key(name):
        if sys.platform == 'darwin':
            return unicodedata.normalize('NFC', name).casefold()
        return os.path.normcase(name)

    def _taken(self, name):
        return self._key(name) in self.reserved or os.path.lexists(os.path.join(self.target, name))

    def plan(self, src, *, duplicate_in_place=False):
        src = os.path.abspath(src)
        os.lstat(src)
        name = os.path.basename(src)
        same = os.path.samefile(os.path.dirname(src), self.target)
        if same and not duplicate_in_place:
            return None
        dst = os.path.join(self.target, name)
        expected = None
        keep = same or self._key(name) in self.reserved
        if not keep and os.path.lexists(dst):
            version = _entry_version(dst)
            decision = self.resolve(name, self.sticky)
            if decision is None:
                self.cancelled = True
                return None
            action, sticky = decision
            if sticky:
                self.sticky = action
            if action == "skip":
                return None
            if action == "overwrite":
                # Replacing a folder must not remove another source in the batch.
                if stat.S_ISDIR(version[2]):
                    for other in self.sources:
                        if _inside_directory(os.path.dirname(os.path.abspath(other)), dst):
                            raise OSError(t("explorer.copy_ancestor"))
                expected = version
            else:
                keep = True
        if keep:
            name = explorer_clipboard.next_free_name(name, self._taken, max_utf8_bytes=255)
            dst = os.path.join(self.target, name)
        _check_local_paths(src, dst, expected)
        self.reserved.add(self._key(name))
        return dst, expected


_local_publish_lock = threading.Lock()


def _publish_local_entry(incoming, dst, staging, expected):
    """Commit a complete entry. Never clean up a backup that failed to restore."""
    with _local_publish_lock:
        if transfer_cancelled():
            raise TransferCancelledError()
        if expected is None:
            rename_new_entry(incoming, dst)
            return
        if _entry_version(dst) != expected:
            raise FileExistsError(t("editor.file_changed_title") + " " + dst)
        if not stat.S_ISDIR(expected[2]) and not stat.S_ISDIR(os.lstat(incoming).st_mode):
            _replace_file(incoming, dst)
            return
        previous = os.path.join(staging, 'previous')
        os.rename(dst, previous)
        try:
            rename_new_entry(incoming, dst)
        except BaseException:
            try:
                rename_new_entry(previous, dst)
            except OSError as exc:
                raise RuntimeError(t("remote.download_restore_failed", target=dst,
                                     backup=previous, error=str(exc))) from exc
            raise


def _copy_file_reporting(src: str, dst: str, report) -> None:
    """copy2 的分块版：每写一块就上报增量字节，让单个大文件也有进度。"""
    check_transfer_cancelled()
    if not stat.S_ISREG(os.lstat(src).st_mode):
        raise shutil.SpecialFileError(src)
    with open(src, 'rb') as fs, open(dst, 'xb') as fd:
        while True:
            check_transfer_cancelled()
            buf = fs.read(_COPY_CHUNK)
            if not buf:
                break
            fd.write(buf)
            report(len(buf))
    try:
        shutil.copystat(src, dst)
    except OSError:
        logger.debug("_copy_file_reporting: copystat failed", exc_info=True)


def copy_local_entry(src: str, dst: str, move: bool = False,
                     on_bytes=None, expected=None, expected_source=None,
                     target_id=None) -> os.stat_result | None:
    """Return the moved entry identity only for an undoable, exclusive rename."""
    src, dst = os.path.abspath(src), os.path.abspath(dst)
    parent = os.path.dirname(dst)
    if target_id is None:
        target_id = _directory_id(parent)
    _verify_directory(parent, target_id)
    _check_local_paths(src, dst, expected)
    original = _entry_version(src)
    if expected_source is not None and original != expected_source:
        raise OSError(t("editor.file_changed_title") + " " + src)
    directory = stat.S_ISDIR(original[2])
    direct = move and original[0] == os.stat(parent).st_dev
    total = 0
    # A directory timestamp alone does not detect edits to existing children.
    # Only cross-volume moves remove a tree after copying it.
    children = {}

    def remember_children(folder, names):
        check_transfer_cancelled()
        for name in names:
            path = os.path.join(folder, name)
            children[path] = _entry_version(path)
        return ()

    def verify_source():
        if _entry_version(src) != original:
            raise OSError(t("editor.file_changed_title") + " " + src)
        for path, version in children.items():
            if _entry_version(path) != version:
                raise OSError(t("editor.file_changed_title") + " " + path)

    def report(delta):
        nonlocal total
        total += delta
        if on_bytes is not None:
            on_bytes(total)

    def copy_file(source, target):
        _copy_file_reporting(source, target, report)

    move_size = local_entry_size(src) if direct and on_bytes is not None else None
    resume = None
    keep_partial = False
    if (not direct and stat.S_ISREG(original[2]) and original[3] >= explorer_resume.MIN_BYTES
            and (expected is None or not stat.S_ISDIR(expected[2]))):
        try:
            resume = explorer_resume.RestartableCopy(src, dst, original)
        except OSError:
            logger.debug("Copy cache unavailable", exc_info=True)
    staging = resume.acquire() if resume else tempfile.mkdtemp(prefix='.stellar-copy-', dir=parent)
    staging_id = _directory_id(staging)
    incoming = os.path.join(staging, 'incoming')
    previous = os.path.join(staging, 'previous')
    committed = False
    try:
        check_transfer_cancelled()
        if direct:
            incoming = src
        elif stat.S_ISLNK(original[2]):
            os.symlink(os.readlink(src), incoming, target_is_directory=os.path.isdir(src))
        elif directory:
            shutil.copytree(src, incoming, symlinks=True, copy_function=copy_file,
                            ignore=remember_children if move else None)
        elif resume:
            try:
                resume.copy(incoming, report)
            except OSError:
                keep_partial = resume.saved
                raise
            try:
                shutil.copystat(src, incoming)
            except OSError:
                logger.debug("Cannot copy file metadata", exc_info=True)
        else:
            copy_file(src, incoming)
        # Resume before verifying identities. A pause can last long enough for
        # either directory to be replaced. Never wait with the publish lock held.
        check_transfer_cancelled()
        undo_entry = os.lstat(src) if direct and expected is None else None
        verify_source()
        _verify_directory(parent, target_id)
        _verify_directory(staging, staging_id)
        if resume:
            resume.verify(staging)
        _publish_local_entry(incoming, dst, staging, expected)
        committed = True
        if move_size is not None:
            report(move_size)
        if move and not direct:
            _verify_directory(parent, target_id)
            verify_source()
            if directory:
                shutil.rmtree(src)
            else:
                os.unlink(src)
        return undo_entry
    finally:
        if resume:
            resume.finish(keep_partial)
        if not keep_partial and (committed or not os.path.lexists(previous)):
            try:
                _verify_directory(parent, target_id)
                _verify_directory(staging, staging_id)
            except OSError:
                logger.warning("Transfer directory changed, skipping cleanup of %s", staging)
            else:
                if resume:
                    try:
                        resume.retire(staging)
                    except OSError:
                        logger.debug("Cannot retire partial copy", exc_info=True)
                else:
                    shutil.rmtree(staging, ignore_errors=True)


class _LocalSearchState:
    """Pair each local scan with the process that must stop when it expires."""

    def __init__(self):
        self.generation = 0
        self._process = None
        self._lock = threading.Lock()

    def invalidate(self):
        with self._lock:
            self.generation += 1
            proc, self._process = self._process, None
        if proc is not None:
            proc.kill()
        return self.generation

    def attach(self, gen, proc):
        with self._lock:
            if gen != self.generation:
                return False
            self._process = proc
            return True

    def detach(self, proc):
        with self._lock:
            if self._process is proc:
                self._process = None


class ExplorerPanel(QWidget, explorer_common.TransferJobHost):
    """Explorer 文件浏览器面板"""

    # 信号
    file_double_clicked = pyqtSignal(str)  # 文件双击信号
    # 请求在内置编辑器中打开文件；第二个参数是跳转行号（0 = 不跳转）
    file_preview_requested = pyqtSignal(str, int)
    file_edit_requested = pyqtSignal(str, int)
    save_file_requested = pyqtSignal()  # 请求保存当前编辑的文件
    save_file_as_requested = pyqtSignal()  # 请求另存为当前编辑的文件
    favorites_changed = pyqtSignal()  # 快捷方式（收藏）增删后通知外部刷新 ★ 菜单
    # 「主页」按钮：回到窗口当前工作目录（顶部 Directory 里的项目路径）。
    # 面板自己不知道那是哪，由宿主窗口接这个信号
    open_git_repository = pyqtSignal(str)
    home_requested = pyqtSignal()
    # 文件树里原地改名后：(旧完整路径, 新完整路径)。编辑器等外部订阅者据此
    # 把打开的文件跟着改过去，否则会继续按旧路径自动保存产生两份文件
    file_renamed = pyqtSignal(str, str)
    # 面板自己删除/移到回收站成功后：(完整路径)
    file_deleted = pyqtSignal(str)
    # 60s 安全网的指纹在工作线程算好后回 GUI 线程：{path: frozenset(names)}
    _fingerprints_ready = pyqtSignal(object)
    # 后台搜索结果回 UI 线程：(generation, items, truncated)
    _search_result_signal = pyqtSignal(int, list, bool)

    # 搜索上限：命中数 / 已扫描条目数（防止超大目录把内存/时间打满）
    _SEARCH_MAX_RESULTS = 2000
    _SEARCH_MAX_SCANNED = 200000

    # 始终不递归进入的大型/缓存/构建目录（文件名与内容搜索共用）。
    # 关键：即便用户开了"显示隐藏文件"，也不应该走进 .git 对象库或 Maven 本地仓库
    # (.m2，常有十万级文件)，否则会把扫描预算耗光、看起来"点了搜索没反应"。
    _SEARCH_SKIP_DIRS = frozenset({
        '.git', '.hg', '.svn', '.m2', '.gradle', 'node_modules', 'target',
        'build', 'dist', '.next', 'out', '.venv', 'venv', '__pycache__',
        '.idea', '.vscode', 'Pods', '.tox', '.mypy_cache', '.pytest_cache',
        '.cache', '.gradle',
    })

    # 内容搜索（纯 Python 回退路径用）：跳过的二进制扩展名、单文件大小上限、
    # 单文件最多取的命中行数、命中行预览长度、最多扫描的文件数（防失控）。
    _CONTENT_SKIP_EXT = frozenset({
        '.png', '.jpg', '.jpeg', '.gif', '.bmp', '.ico', '.icns', '.webp', '.tiff',
        '.pdf', '.zip', '.gz', '.tar', '.bz2', '.xz', '.7z', '.rar',
        '.dmg', '.pkg', '.iso', '.exe', '.dll', '.so', '.dylib', '.bin',
        '.o', '.a', '.lib', '.class', '.pyc', '.pyo', '.jar',
        '.mp3', '.mp4', '.mov', '.avi', '.mkv', '.flv', '.wav', '.flac', '.aac',
        '.woff', '.woff2', '.ttf', '.otf', '.eot', '.psd', '.sketch', '.svg',
    })
    _CONTENT_MAX_FILE_BYTES = 2 * 1024 * 1024  # 单文件超过 2MB 跳过
    _CONTENT_MAX_PER_FILE = 50  # 单文件最多展示的命中行数
    _CONTENT_PREVIEW_LEN = 200  # 命中行预览最大字符数
    _CONTENT_MAX_FILES = 60000  # 纯 Python 内容搜索最多读取的文件数

    # 配置文件里"是否显示隐藏文件"的键名（与 main_window 共用 .smart_terminal_config.json）
    CONFIG_KEY_SHOW_HIDDEN = 'explorer_show_hidden'
    # 是否隐藏 .DS_Store / __pycache__ 这类系统垃圾（默认隐藏）
    CONFIG_KEY_HIDE_JUNK = 'explorer_hide_junk'
    # 双击目录是"进入那一层（换根）"还是"就地展开"。默认展开 —— 换根是
    # 改变浏览方式的大动作，得用户自己选。
    CONFIG_KEY_DBLCLICK_ENTER = 'explorer_double_click_enter'
    # 排序方式 / 升降序的键名
    CONFIG_KEY_SORT_KEY = 'explorer_sort_key'
    CONFIG_KEY_SORT_DESC = 'explorer_sort_desc'

    # 排序键 -> QFileSystemModel 列号（0 名称 / 1 大小 / 2 类型 / 3 修改日期）
    _SORT_COLUMN = {'name': 0, 'size': 1, 'type': 2, 'modified': 3}

    def __init__(self, theme: dict = None, parent=None):
        super().__init__(parent)
        self._pending_local_request = None
        self._back_dirs = deque(maxlen=100)
        self._forward_dirs = deque(maxlen=100)
        self._move_history = deque(maxlen=100)
        self._redo_history = deque(maxlen=100)
        self.move_target_open = None
        self.theme = theme or {}
        self._current_path = os.path.expanduser("~")
        self._editing_file = None  # 当前正在编辑的文件路径
        # 是否显示隐藏文件（以点开头），从配置读取，默认隐藏
        cfg = app_config.read_config()
        self._show_hidden = bool(cfg.get(self.CONFIG_KEY_SHOW_HIDDEN, False))
        self.single_preview = bool(cfg.get('explorer_single_preview', True))
        self.project_filters = self._load_project_filters(cfg, self._current_path)
        self._hide_junk = bool(cfg.get(
            self.CONFIG_KEY_HIDE_JUNK, True))
        self._dblclick_enter = bool(cfg.get(
            self.CONFIG_KEY_DBLCLICK_ENTER, False))
        # 排序方式（默认按名称升序），从配置读取
        self._sort_key, self._sort_desc = self._load_sort(cfg)

        # 文件搜索状态：generation 用于丢弃过期的后台结果
        self._local_search = _LocalSearchState()
        self.destroyed.connect(self._local_search.invalidate)
        # 搜索模式：'name' 按文件名 / 'content' 按文件内容
        self._search_mode = 'name'

        self._refresh_after_edit = False
        self._reveal_index = None
        self._refresh_scroll = None
        self._pending_external_open = None
        self._external_open_timer = QTimer(self)
        self._external_open_timer.setInterval(25)
        self._external_open_timer.timeout.connect(self._finish_external_open)
        self._setup_ui()
        self._connect_signals()

        # 输入防抖：停止输入 250ms 后才真正发起递归搜索
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self._start_search)
        self._search_result_signal.connect(self._on_search_results)

        # 自动刷新兜底：QFileSystemModel 已经通过 FSEvents 监听本地变更；
        # 这里只是一道保险，60s 检查一次根目录 + 所有已展开目录的条目集合，
        # 差异时才 refresh。没差异 = 几次 os.listdir，开销可忽略。
        # path -> frozenset(条目名)；path 不在 dict 里表示基线未建立
        # （不能用空集合当"未初始化"哨兵——空目录的合法指纹就是空集合）。
        self._auto_refresh_fingerprints: dict = {}
        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.setInterval(60_000)
        self._auto_refresh_timer.timeout.connect(self._auto_refresh_tick)
        self._fingerprints_ready.connect(self._on_fingerprints_ready)
        self._fingerprint_inflight = False
        # 本地文件系统重操作（复制/移动/删除、指纹扫描）的工作线程；
        # GUI 线程只负责冲突询问与进度窗口
        self._local_pool: Optional[ThreadPoolExecutor] = None
        self._auto_refresh_timer.start()

    # ---- 隐藏文件显示开关（持久化到共享配置） ----

    def _save_show_hidden(self):
        app_config.update_config({self.CONFIG_KEY_SHOW_HIDDEN: self._show_hidden},
                                 description='explorer')

    # ---- 排序方式（持久化到共享配置） ----

    def _load_sort(self, cfg) -> tuple:
        key = cfg.get(self.CONFIG_KEY_SORT_KEY, 'name')
        if key not in self._SORT_COLUMN:
            key = 'name'
        return key, bool(cfg.get(self.CONFIG_KEY_SORT_DESC, False))

    def _save_sort(self):
        app_config.update_config({
            self.CONFIG_KEY_SORT_KEY: self._sort_key,
            self.CONFIG_KEY_SORT_DESC: self._sort_desc,
        }, description='explorer-sort')

    def _apply_sort(self):
        """把当前排序方式应用到 QFileSystemModel（会立即反映到视图）。"""
        if not hasattr(self, 'model'):
            return
        col = self._SORT_COLUMN.get(self._sort_key, 0)
        order = (Qt.SortOrder.DescendingOrder if self._sort_desc
                 else Qt.SortOrder.AscendingOrder)
        self.model.sort(col, order)
        self._proxy.sort(0)

    def get_sort(self) -> tuple:
        """返回 (sort_key, descending)，供设置菜单勾选当前项。"""
        return self._sort_key, self._sort_desc

    def set_sort(self, key: str, desc: bool):
        """设置排序方式：立即应用 + 持久化。"""
        if key not in self._SORT_COLUMN:
            key = 'name'
        desc = bool(desc)
        if key == self._sort_key and desc == self._sort_desc:
            return
        self._sort_key = key
        self._sort_desc = desc
        self._apply_sort()
        self._save_sort()

    @staticmethod
    def _build_filter() -> "QDir.Filter":
        # The proxy controls hidden rows; the source must retain root ancestors.
        return QDir.Filter.AllDirs | QDir.Filter.Files | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden

    @staticmethod
    def _load_project_filters(cfg, root):
        defaults = ['.pytest_cache', '.ruff_cache', '.mypy_cache',
                    '.smart_terminal_config.lock', '.smart_terminal_crash.log', '.smart_terminal_native.log']
        projects = cfg.get('explorer_project_filters', {})
        folder = Path(os.path.realpath(root))
        if isinstance(projects, dict):
            for ancestor in (folder, *folder.parents):
                values = projects.get(str(ancestor))
                if isinstance(values, list):
                    return tuple(p for p in values if isinstance(p, str))
        return tuple(defaults)

    def set_project_filters(self, values):
        patterns = tuple(dict.fromkeys(p.strip() for p in values if p.strip()))
        root = os.path.realpath(self._current_path)
        def save(cfg):
            projects = cfg.get('explorer_project_filters')
            if not isinstance(projects, dict):
                projects = cfg['explorer_project_filters'] = {}
            projects[root] = list(patterns)
        app_config.update_config_with(save, description='explorer-project-filters')
        self.project_filters = self._proxy.project_filters = patterns
        self._proxy.invalidateFilter()
        self._on_search_text_changed(self.search_edit.text())

    def set_single_preview(self, enabled):
        self.single_preview = enabled
        app_config.update_config({'explorer_single_preview': enabled})

    def _preview_clicked(self, index):
        if not self.single_preview or QApplication.keyboardModifiers() != Qt.KeyboardModifier.NoModifier:
            return
        path = self._proxy.filePath(index)
        if os.path.isfile(path) and self._editor_can_display(path):
            self.file_preview_requested.emit(path, 0)
            self.tree_view.setFocus(Qt.FocusReason.MouseFocusReason)

    def is_showing_hidden(self) -> bool:
        return self._show_hidden

    def is_hiding_junk(self) -> bool:
        return self._hide_junk

    def set_hide_junk(self, hide: bool):
        """开关系统垃圾文件（.DS_Store 等）的显示，并持久化。"""
        hide = bool(hide)
        if hide == self._hide_junk:
            return
        self._hide_junk = hide
        self._proxy.set_hide_junk(hide)
        if self.search_edit.text().strip():
            self._on_search_text_changed(self.search_edit.text())
        app_config.update_config({self.CONFIG_KEY_HIDE_JUNK: hide})

    @staticmethod
    def _parent_dir(path: str):
        """上一级目录；已经在文件系统根则返回 None。

        不能先 rstrip 掉分隔符再取 dirname：Windows 上 "C:\\" 会变成 "C:"，
        dirname("C:") 是空串，于是"根"被当成还能再往上退（CI 实翻）。
        normpath 之后直接 dirname，根目录的 dirname 就是它自己。
        """
        if not path:
            return None
        current = os.path.normpath(os.path.abspath(path))
        parent = os.path.dirname(current)
        if not parent or parent == current or not os.path.isdir(parent):
            return None
        return parent

    def eventFilter(self, obj, event):        # noqa: N802 — Qt 回调
        if event.type() in (
                QEvent.Type.Wheel, QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress):
            self._refresh_scroll = None
            self._reveal_index = None
        if self._pending_external_open is not None:
            viewport, _ = self._pending_external_open
            if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                    or (obj is viewport and event.type() in (QEvent.Type.Hide, QEvent.Type.WindowDeactivate))):
                self._external_open_timer.stop()
                self._pending_external_open = None
            elif (obj is viewport and event.type() == QEvent.Type.MouseButtonRelease
                  and event.button() == Qt.MouseButton.LeftButton):
                # Consume the matching release too. If Shift came up first,
                # the view would otherwise emit a plain click and preview.
                self._external_open_timer.start()
                return True
        # Use the actual double-click target, never the Shift-selected range.
        if (event.type() == QEvent.Type.MouseButtonDblClick
                and event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() == Qt.KeyboardModifier.ShiftModifier):
            pos = event.position().toPoint()
            path = None
            if obj is self.tree_view.viewport():
                self.tree_view._cancel_pending_rename()
                index = self.tree_view.indexAt(pos)
                if index.isValid():
                    path = self._proxy.filePath(index)
            elif obj is self.search_results.viewport():
                item = self.search_results.itemAt(pos)
                data = item.data(Qt.ItemDataRole.UserRole) if item else None
                if data and not data[1]:
                    path = data[0]
            if path and os.path.isfile(path):
                self._pending_external_open = (obj, path)
                return True
        # Cocoa treats Command-Up as a text navigation key in the search field.
        if (sys.platform == 'darwin' and obj is getattr(self, 'search_edit', None)
                and event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress)
                and event.key() == Qt.Key.Key_Up
                and event.modifiers() == Qt.KeyboardModifier.ControlModifier):
            event.accept()
            if event.type() == QEvent.Type.KeyPress:
                self.go_up()
            return True
        if (obj is getattr(self, 'path_edit', None)
                and event.type() == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Escape):
            self._end_path_edit()
            return True
        return super().eventFilter(obj, event)

    def _begin_path_edit(self):
        """双击面包屑 → 换成可编辑的路径框，全选好直接改。"""
        self.breadcrumb.hide()
        self.path_edit.setText(self._current_path)
        self.path_edit.show()
        self.path_edit.setFocus()
        self.path_edit.selectAll()

    def _end_path_edit(self):
        self.path_edit.hide()
        self.breadcrumb.show()
        self.tree_view.setFocus()

    def _on_path_edited(self):
        """路径栏回车：目录存在就跳过去，否则把文字还原（不静默吞掉）。"""
        text = (self.path_edit.text() or "").strip()
        path = os.path.expanduser(text)
        if path and not os.path.isabs(path):
            path = os.path.normpath(os.path.join(self._current_path, path))
        if path and os.path.isdir(path):
            self.set_root_path(path)
        else:
            self._sync_path_edit()
        if self.path_edit.isVisible():
            self._end_path_edit()

    def _sync_path_edit(self):
        """把路径栏文字/提示同步成当前根目录。"""
        edit = getattr(self, 'path_edit', None)
        if edit is None:
            return
        if edit.text() != self._current_path:
            edit.setText(self._current_path)
        # 光标顶到末尾：栏太窄时露出的是路径尾巴（当前目录及其上一两级），
        # 那才是"我在哪"的关键信息；开头的 /Users/xxx 反而没用
        edit.setCursorPosition(len(self._current_path or ""))
        edit.setToolTip(self._current_path)
        crumb = getattr(self, 'breadcrumb', None)
        if crumb is not None:
            crumb.set_path(self._current_path)

    def go_up(self):
        """回到上一级目录（已经在文件系统根就什么都不做）。"""
        parent = self._parent_dir(self._current_path or os.path.expanduser("~"))
        if parent is None:
            return False
        self.set_root_path(parent)
        return True

    def _sync_up_button(self):
        """在文件系统根上就禁用「上一级」，免得点了没反应像是坏了。"""
        btn = getattr(self, 'up_btn', None)
        if btn is None:
            return
        btn.setEnabled(self._parent_dir(self._current_path or "") is not None)

    def is_double_click_enter(self) -> bool:
        return self._dblclick_enter

    def set_double_click_enter(self, enabled: bool):
        """双击目录：进入该目录（True）还是就地展开（False）。"""
        enabled = bool(enabled)
        if enabled == self._dblclick_enter:
            return
        self._dblclick_enter = enabled
        app_config.update_config({self.CONFIG_KEY_DBLCLICK_ENTER: enabled})

    def set_show_hidden(self, show: bool):
        """切换是否显示隐藏文件，并立即应用 + 持久化。"""
        show = bool(show)
        if show == self._show_hidden:
            return
        self._show_hidden = show
        if hasattr(self, '_proxy'):
            self._proxy.set_hide_dot_files(not show)
        self._save_show_hidden()
        if self.search_edit.text().strip():
            self._on_search_text_changed(self.search_edit.text())

    def _fit_toolbar(self):
        # Allow for a useful search field even with the transfer dialog collapsed.
        available = self.width()
        self.operations.set_compact(available < 310)
        if not self._transfer_chip.isHidden():
            available -= self._transfer_chip.sizeHint().width() + 4
        compact, stacked = available < 340, available < 255
        if self._toolbar_mode == (compact, stacked):
            return
        self._toolbar_mode = compact, stacked
        direction = QHBoxLayout.Direction
        self._toolbar.setDirection(direction.TopToBottom if stacked else direction.LeftToRight)
        for row in (self._toolbar, self._navigation, self._search_row):
            row.setSpacing(2 if compact else 4)
        for button in self._nav_buttons:
            button.setFixedSize(26 if compact else 30, 28)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_toolbar()

    def _set_transfer_chip_visible(self, visible):
        super()._set_transfer_chip_visible(visible)
        self._fit_toolbar()

    def _setup_ui(self):
        """设置 UI"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 目录导航和搜索各自成组，窄侧栏可换行。
        # 文件名模式：多关键词（空格分隔）递归匹配名称；
        # 内容模式：在文件内容中递归查找（优先用 ripgrep，缺失则纯 Python 回退）。
        self._toolbar = QHBoxLayout()
        self._toolbar.setContentsMargins(4, 4, 4, 4)
        self._navigation = QHBoxLayout()
        self._search_row = QHBoxLayout()
        self._toolbar.addLayout(self._navigation)
        self._toolbar.addLayout(self._search_row, 1)

        self.back_dir_button = QToolButton()
        self.forward_dir_button = QToolButton()
        self.back_dir_button.clicked.connect(lambda: self._navigate_history(False))
        self.forward_dir_button.clicked.connect(lambda: self._navigate_history(True))
        self._sync_directory_history()

        # 「上一级」：换根之后必须有路可回。以前这个面板的根只由主窗口
        # 路径栏驱动，所以没这个按钮；加了双击进入之后不给回路 = 把人困住。
        self.up_btn = QToolButton()
        self.up_btn.clicked.connect(self.go_up)

        # 主页：一键回到窗口工作目录。往上翻了几层想回项目根，不用逐级点回去
        self.home_btn = QToolButton()
        self.home_btn.clicked.connect(self.home_requested.emit)
        self._nav_buttons = (self.back_dir_button, self.forward_dir_button, self.up_btn, self.home_btn)
        for btn in self._nav_buttons:
            btn.setIconSize(QSize(17, 17))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._navigation.addWidget(btn)
        self._navigation.addStretch()

        self.search_mode_btn = QToolButton()
        self.search_mode_btn.setCheckable(True)
        self.search_mode_btn.setText("Aa")
        self.search_mode_btn.setToolTip(t("search.mode_filename"))
        self.search_mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.search_mode_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.search_mode_btn.toggled.connect(self._on_search_mode_toggled)
        self._search_row.addWidget(self.search_mode_btn)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(t("search.placeholder"))
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.installEventFilter(self)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self._search_row.addWidget(self.search_edit, 1)

        # 传输进度窗口被收起时才出现：点一下把窗口叫回来
        self._transfer_chip = QPushButton(t("transfer.reopen"))
        self._transfer_chip.setFixedHeight(22)
        self._transfer_chip.setToolTip(t("transfer.reopen_tooltip"))
        self._transfer_chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self._transfer_chip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._transfer_chip.clicked.connect(self._reopen_transfer_job)
        self._transfer_chip.hide()
        self._toolbar.addWidget(self._transfer_chip)
        layout.addLayout(self._toolbar)
        self._toolbar_mode = None

        # 当前所在目录：这个面板以前从不显示自己的路径（根只由主窗口顶部
        # 那条路径栏驱动），侧边栏嵌入模式下根本看不见，进到深层就不知道
        # 自己在哪。可编辑，回车跳转，与远程面板一致。
        self.breadcrumb = _BreadcrumbBar()
        # Let the breadcrumb collapse before it crowds out the path controls.
        self.breadcrumb.setMinimumWidth(1)
        self.breadcrumb.setToolTip(self._current_path)
        self.breadcrumb.path_selected.connect(self.set_root_path)
        self.breadcrumb.edit_requested.connect(self._begin_path_edit)
        self.breadcrumb.segment_context_requested.connect(self._show_path_context_menu)

        # 手敲路径用的输入框：平时藏着，双击面包屑才露出来
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText(t("explorer.path_placeholder"))
        self.path_edit.setText(self._current_path)
        self.path_edit.setToolTip(self._current_path)
        self.path_edit.returnPressed.connect(self._on_path_edited)
        self.path_edit.installEventFilter(self)   # Esc 取消编辑
        self.path_edit.hide()

        path_bar = QHBoxLayout()
        path_bar.setContentsMargins(0, 0, 0, 4)
        path_bar.setSpacing(0)
        path_bar.addWidget(self.breadcrumb, 1)
        path_bar.addWidget(self.path_edit, 1)
        self.operations = ExplorerOperations(self)
        self._navigation.addWidget(self.operations.button)
        self._fit_toolbar()
        layout.addLayout(path_bar)

        # 搜索结果列表（扁平展示命中项；默认隐藏，搜索时替换 tree_view）。
        # 在此处先创建，确保 _update_style() 引用时已存在；稍后再加入布局。
        self.search_results = explorer_common.ExplorerSearchResults()
        self.search_results.viewport().installEventFilter(self)
        self.search_results.setObjectName("explorerSearchResults")
        self.search_results.folder_requested.connect(self._new_folder_from_result)
        self.search_results.setUniformItemSizes(True)
        self.search_results.setVisible(False)
        self.search_results.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.search_results.customContextMenuRequested.connect(self._show_search_result_menu)
        self.search_results.itemClicked.connect(self._preview_search_result)
        self.search_results.open_requested.connect(self._open_search_result)

        # The directory worker is stopped when its parent model is destroyed.
        self.model = FilteredFileSystemModel(self)
        self.model.setRootPath("")
        # Keep hidden ancestors in the source model when navigating directly to them.
        self.model.setFilter(self._build_filter())
        # 允许通过模型对文件/文件夹原地重命名
        self.model.setReadOnly(False)
        self.model.fileRenamed.connect(self._on_model_file_renamed)
        self.model.directoryLoaded.connect(self._restore_tree_root_after_load)

        # The view filters both native hidden attributes and dot-prefixed names.
        self._proxy = _DotFileProxy(self)
        self._proxy.setSourceModel(self.model)
        self._proxy.set_hide_dot_files(not self._show_hidden)
        self._proxy.project_filters = self.project_filters
        self._proxy.set_hide_junk(self._hide_junk)

        # 树形视图（自定义子类，支持把 file:// URL 拖入并复制）
        self.tree_view = _LocalDropTreeView(self)
        self.tree_view.setObjectName("explorerFileTree")
        self.file_lists = (self.tree_view, self.search_results)
        self.tree_view.setUniformRowHeights(True)
        self.tree_view.setModel(self._proxy)
        self._proxy.layoutChanged.connect(self._keep_reveal_visible)
        self.tree_view.verticalScrollBar().rangeChanged.connect(self._keep_reveal_visible)
        self.tree_view.setRootIndex(self._proxy.mapFromSource(self.model.index(self._current_path)))

        # 隐藏不需要的列（只显示文件名）
        self.tree_view.setHeaderHidden(True)
        self.tree_view.hideColumn(1)  # Size
        self.tree_view.hideColumn(2)  # Type
        self.tree_view.hideColumn(3)  # Date Modified

        # 设置选择模式：ExtendedSelection 让 Cmd/Shift 多选生效，方便批量删除/复制
        self.tree_view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

        # 编辑触发：仅 F2 / 代码触发，避免双击/单击意外进入重命名（双击仍用于打开文件）
        self.tree_view.setEditTriggers(QAbstractItemView.EditTrigger.EditKeyPressed)

        # 重命名时默认只选中"基名"，扩展名保留不选
        self.tree_view.setItemDelegate(_RenameNameOnlyDelegate(self.tree_view))
        self.tree_view.itemDelegate().closeEditor.connect(self._on_rename_editor_closed)
        for widget in (self.tree_view, self.tree_view.viewport(), self.tree_view.verticalScrollBar()):
            widget.installEventFilter(self)

        # 关闭展开/收起动画：动画会对所有新出现的行反复重新布局+重绘，
        # 大目录（几十个文件）展开/收起时明显卡顿；关掉后即时完成。
        self.tree_view.setAnimated(False)
        # 双击目录的展开/收起由 _on_double_click 自己切换（那里还要区分
        # 「双击进入目录」模式）。必须关掉 QTreeView 自带的双击展开：它在
        # 发完 doubleClicked 信号之后还会再切换一次，两次互相抵消——首次
        # 双击时子项尚未装载、Qt 那次不生效所以能展开，之后子项已在，
        # 每次双击都是「收起再展开」，表现为文件夹弹开后再也合不上。
        self.tree_view.setExpandsOnDoubleClick(False)
        self.tree_view.setTextElideMode(Qt.TextElideMode.ElideMiddle)

        # 允许拖拽
        self.tree_view.setDragEnabled(True)
        self.tree_view.setAcceptDrops(True)
        self.tree_view.setDropIndicatorShown(True)

        # 应用样式
        self._update_style()

        # 应用持久化的排序方式（默认名称升序）
        self._apply_sort()

        layout.addWidget(self.tree_view)
        layout.addWidget(self.search_results, 1)

    def _connect_signals(self):
        """连接信号"""
        self.tree_view.clicked.connect(self._preview_clicked)
        self.tree_view.doubleClicked.connect(self._on_double_click)
        self.tree_view.customContextMenuRequested.connect(self._show_context_menu)

        # Qt 在 macOS 上将 Command 映射为 Ctrl；仅 Explorer 内有焦点时导航，
        # 不抢终端的 Cmd+↑（跳转历史）或其它窗口的按键。
        self._go_up_shortcut = QShortcut(
            QKeySequence('Ctrl+Up' if sys.platform == 'darwin' else 'Alt+Up'), self)
        self._go_up_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._go_up_shortcut.activated.connect(self.go_up)
        self.apply_language()

        # Cmd+C / Cmd+X / Cmd+V — 当 tree_view 或其子项有焦点时触发
        copy_sc = QShortcut(QKeySequence.StandardKey.Copy, self.tree_view)
        copy_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        copy_sc.activated.connect(lambda: self._clipboard_copy_selection(None))

        cut_sc = QShortcut(QKeySequence.StandardKey.Cut, self.tree_view)
        cut_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        cut_sc.activated.connect(lambda: self._clipboard_copy_selection(None, cut=True))

        paste_sc = QShortcut(QKeySequence.StandardKey.Paste, self.tree_view)
        paste_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        paste_sc.activated.connect(self._paste_via_shortcut)

        QApplication.clipboard().dataChanged.connect(self.tree_view._clipboard_changed)
        # Only the tree owns these keys, never a text or inline rename editor.
        for chord, callback in (
            ('Ctrl+Alt+V', lambda: self._move_here(self._selected_target_directory())),
            ('Ctrl+D', lambda: self._duplicate_selection()),
            ('Ctrl+I', lambda: self._show_file_info()),
            ('Ctrl+Shift+.', lambda: self.set_show_hidden(not self.is_showing_hidden())),
            ('Ctrl+Down', self._open_current_entry),
            ('Ctrl+Shift+G', self._begin_path_edit),
            ('Ctrl+[', lambda: self._navigate_history(False)),
            ('Ctrl+]', lambda: self._navigate_history(True)),
            ('Ctrl+Alt+C', lambda: self._copy_selected_paths()),
            ('Space', lambda: self._preview_selection()),
        ):
            shortcut = QShortcut(QKeySequence(chord), self.tree_view)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(callback)

    def _open_current_entry(self):
        index = self.tree_view.currentIndex()
        if not index.isValid():
            return
        self.tree_view._cancel_pending_rename()
        path = self._proxy.filePath(index)
        if os.path.isdir(path):
            self.set_root_path(path)
        else:
            self._on_double_click(index)

    def _show_file_info(self, path=None):
        if not path:
            index = self.tree_view.currentIndex()
            if not index.isValid():
                return
            path = self._proxy.filePath(index)
        try:
            info = os.lstat(path)
            kind = t("explorer.folder" if stat.S_ISDIR(info.st_mode) else "explorer.file")
            if stat.S_ISLNK(info.st_mode):
                kind = "↗ " + os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                kind = Path(path).suffix or kind
            def details(size):
                return t("explorer.info_body", kind=kind, size=size,
                         modified=datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                         mode=stat.filemode(info.st_mode))

            if not stat.S_ISDIR(info.st_mode):
                QMessageBox.information(self, t("explorer.info"),
                                        path + "\n\n" + details(f"{info.st_size:,} B"))
                return
            # Keep browsing while the directory is scanned. The timer belongs
            # to this prompt, so a late result cannot update a different one.
            box = QMessageBox(self)
            box.setWindowTitle(t("explorer.info"))
            box.setText(os.path.basename(path) or path)
            box.setDetailedText(path)
            box.setStandardButtons(QMessageBox.StandardButton.Close)
            box.setInformativeText(details("…"))
            box.show()
            request = TransferCancellation()
            box.finished.connect(lambda *_: request.cancel())
            box.destroyed.connect(request.cancel)
            def scan_directory():
                size = local_entry_size(path)
                if not os.path.samestat(info, os.lstat(path)):
                    raise OSError(t("editor.file_changed_title"))
                if not size:
                    with os.scandir(path) as entries:
                        if next(entries, None) is not None:
                            return "—"
                return f"{size:,} B"

            scan = self._local_executor().submit(request.wrap(scan_directory))
            timer = QTimer(box)

            def update():
                if not scan.done():
                    return
                timer.stop()
                if request.cancelled() or scan.cancelled():
                    return
                try:
                    box.setInformativeText(details(scan.result()))
                except (OSError, RuntimeError) as exc:
                    box.setInformativeText(str(exc))
                box._fit_content()

            timer.timeout.connect(update)
            timer.start(80)
        except (OSError, ValueError, OverflowError) as exc:
            QMessageBox.warning(self, t("explorer.error"), str(exc))

    def _copy_selected_paths(self, anchor=None):
        paths = self._selection_paths_including(anchor)
        if paths:
            self._copy_path("\n".join(map(os.path.abspath, paths)))

    def _preview_selection(self, anchor=None):
        path = anchor or self._proxy.filePath(self.tree_view.currentIndex())
        if path and os.path.isfile(path) and self._editor_can_display(path):
            self.file_preview_requested.emit(path, 0)
            self.tree_view.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _duplicate_selection(self, anchor=None):
        paths = _outermost_paths(self._selection_paths_including(anchor))
        if paths:
            self._clipboard_paste_into(os.path.dirname(paths[0]),
                                       items=[("local", p) for p in paths], duplicate=True)

    def _select_destinations(self, paths):
        if not paths or self.search_edit.text() or not self._current_path:
            return
        selection = self.tree_view.selectionModel()
        flags = QItemSelectionModel.SelectionFlag
        root = Path(self._current_path)
        groups = {}
        for path in paths:
            if not Path(path).is_relative_to(root):
                continue
            index = self._proxy.mapFromSource(self.model.index(path))
            if index.isValid():
                if not groups:
                    self._refresh_scroll = None
                    self.tree_view.scrollTo(index)
                # Inserting another entry can change existing proxy row numbers.
                groups.setdefault(os.path.dirname(path), []).append(QPersistentModelIndex(index))
        if not groups:
            return
        selected = QItemSelection()
        first = QModelIndex(next(iter(groups.values()))[0])
        # Coalesce contiguous rows so Qt does not check thousands of individual
        # selection ranges every time the tree lays out the destination.
        for indexes in groups.values():
            start = last = None
            for index in sorted(indexes, key=lambda i: i.row()):
                if not index.isValid():
                    continue
                if last is None or index.row() != last.row() + 1:
                    if last is not None:
                        selected.select(QModelIndex(start), QModelIndex(last))
                    start = index
                last = index
            if last is not None:
                selected.select(QModelIndex(start), QModelIndex(last))
        selection.select(selected, flags.ClearAndSelect | flags.Rows)
        selection.setCurrentIndex(first, flags.NoUpdate)

    def _move_here(self, target_dir, expected_items=None):
        # A menu can outlive its clipboard selection. Don't move a new batch.
        if expected_items is not None and explorer_clipboard.effective_items() != expected_items:
            return
        self._clipboard_paste_into(target_dir, move_mode=True)

    def _add_paste_actions(self, menu, target_dir):
        items = explorer_clipboard.effective_items()
        if not items:
            return
        paste = menu.addAction(t("explorer.paste_with_label", label=explorer_clipboard.describe()))
        paste.triggered.connect(lambda: self._clipboard_paste_into(target_dir))
        if not explorer_clipboard.is_cut() and all(item[0] == 'local' for item in items):
            caption = t("explorer.move_here")
            caption += "\t" + QKeySequence('Ctrl+Alt+V').toString(QKeySequence.SequenceFormat.NativeText)
            move = menu.addAction(caption)
            move.triggered.connect(lambda: self._move_here(target_dir, items))

    def _paste_via_shortcut(self):
        """Cmd+V：粘贴到当前选中项目录（或当前根目录）"""
        self._clipboard_paste_into(self._selected_target_directory())

    def _selected_target_directory(self):
        for idx in self.tree_view.selectionModel().selectedIndexes():
            if idx.column() != 0:
                continue
            p = self._proxy.filePath(idx)
            if not p:
                continue
            return p if os.path.isdir(p) else os.path.dirname(p)
        return self._current_path or os.path.expanduser("~")

    def _update_style(self):
        """更新样式"""
        bg_dark = self.theme.get('bg_dark', '#1a1a2e')
        bg_medium = self.theme.get('bg_medium', '#16213e')
        bg_hover = self.theme.get('bg_hover', '#4d4d6c')
        text = self.theme.get('text', '#eaeaea')
        text_dim = self.theme.get('text_dim', '#888888')
        border = self.theme.get('border', '#3d3d5c')
        accent = self.theme.get('accent', '#667eea')
        selection_bg = self.theme.get('file_list_selection', accent)

        self.tree_view.set_mark_colors(bg_dark, text, text_dim, border)
        self.model.hidden_color = self.tree_view.mark_color
        self.breadcrumb.set_colors(text, text_dim)
        navigation_style = f"""
            QToolButton {{
                background-color: {bg_medium}; border: 1px solid {border};
                border-radius: 4px; padding: 0;
            }}
            QToolButton:hover:enabled {{ background-color: {bg_hover}; border-color: {accent}; }}
            QToolButton:pressed {{ background-color: {border}; }}
        """
        dim = QColor(text_dim)
        dim.setAlphaF(.55)
        for button, kind in zip(self._nav_buttons, ('back', 'forward', 'up', 'home')):
            size = button.iconSize().width()
            icon = _make_git_tool_icon(kind, text, size)
            icon.addPixmap(_make_git_tool_icon(kind, dim, size).pixmap(size * 3, size * 3), icon.Mode.Disabled)
            button.setIcon(icon)
            button.setStyleSheet(navigation_style)
        path_style = f"""
            QToolButton {{ background: transparent; border: none; border-radius: 5px;
                           padding: 0 3px; color: {text}; }}
            QToolButton:enabled:hover {{ background-color: {bg_hover}; }}
            QToolButton:enabled:pressed {{ background-color: {border}; }}
            QToolButton::menu-indicator {{ image: none; width: 0; }}
        """
        self._transfer_chip.setStyleSheet(
            f"QPushButton {{ color: {text}; background: {bg_medium}; border: 1px solid {border};"
            f" border-radius: 4px; padding: 0 5px; }}"
            f"QPushButton:hover {{ background: {bg_hover}; border-color: {accent}; }}")
        self.operations.button.setStyleSheet(path_style)
        self.operations.set_icons(_make_git_tool_icon('history', text_dim, 16),
                                  _make_git_tool_icon('list', accent, 16))
        self.path_edit.setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none;"
            f" color: {text_dim}; padding: 0 2px; font-size: 11px; }}"
            f"QLineEdit:focus {{ color: {text}; }}")

        self.setStyleSheet(f"""
            QWidget {{
                background-color: {bg_dark};
            }}
        """)

        # Inset the painted handle only, keeping the full 10px drag target.
        scrollbar_css = f"""
            QScrollBar {{ background-color: {bg_dark}; border: none; margin: 0; }}
            QScrollBar:vertical {{ width: 10px; }}
            QScrollBar:horizontal {{ height: 10px; }}
            QScrollBar::handle {{ background-color: {border}; border-radius: 3px; }}
            QScrollBar::handle:vertical {{ margin: 0 2px; min-height: 20px; }}
            QScrollBar::handle:horizontal {{ margin: 2px 0; min-width: 20px; }}
            QScrollBar::handle:hover, QScrollBar::handle:pressed {{ background-color: {text_dim}; }}
            QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; border: none; }}
            QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
        """
        explorer_common.style_file_list(self.tree_view, theme_css=f"""
            QTreeView {{
                padding-left: 15px;
                background-color: {bg_dark};
                color: {text};
                border: none;
                outline: none;
            }}
            QTreeView::item {{
                padding: 4px 0;
                border: none;
            }}
            QTreeView::item:hover {{
                background-color: {bg_hover};
            }}
            QTreeView::item:selected {{
                background-color: {selection_bg};
                color: white;
            }}
            /* 原地重命名时的编辑框 —— 显式控制配色和边距以避免文本被裁切 */
            QTreeView QLineEdit {{
                background-color: {bg_dark};
                color: {text};
                border: 1px solid {accent};
                padding: 0 4px;
                margin: 0;
                min-height: 18px;
                selection-background-color: {accent};
                selection-color: white;
            }}
            {scrollbar_css}
        """)

        # 搜索框外边距由工具栏提供。
        self.search_edit.setStyleSheet(f"""
            QLineEdit {{
                background-color: {bg_medium};
                color: {text};
                border: 1px solid {border};
                border-radius: 4px;
                padding: 4px 8px;
            }}
            QLineEdit:focus {{ border: 1px solid {accent}; }}
        """)

        # 文件名 / 内容 搜索模式切换按钮：选中（内容模式）时高亮
        self.search_mode_btn.setStyleSheet(f"""
            QToolButton {{
                background-color: {bg_medium};
                color: {text_dim};
                border: 1px solid {border};
                border-radius: 4px;
                padding: 4px 6px;
                font-weight: bold;
            }}
            QToolButton:hover {{ color: {text}; border: 1px solid {accent}; }}
            QToolButton:checked {{
                background-color: {accent};
                color: white;
                border: 1px solid {accent};
            }}
        """)

        # 搜索结果列表
        explorer_common.style_file_list(self.search_results, theme_css=f"""
            QListWidget {{
                background-color: {bg_dark};
                color: {text};
                border: none;
                outline: none;
            }}
            QListWidget::item {{ padding: 4px 8px; }}
            QListWidget::item:hover {{ background-color: {bg_hover}; }}
            QListWidget::item:selected {{ background-color: {selection_bg}; color: white; }}
            {scrollbar_css}
        """)

    @staticmethod
    def _rename_entry(src, dst):
        # QFile.rename refuses an occupied destination. Keep moves on one
        # volume so undo can identify the same directory entry after renaming.
        stat = os.lstat(src)
        if stat.st_dev != os.stat(os.path.dirname(dst)).st_dev:
            raise OSError(t("explorer.move_volume"))
        entry = QFile(src)
        if os.path.lexists(dst):
            raise FileExistsError(dst)
        if not entry.rename(dst):
            raise OSError(entry.errorString())
        return stat

    def _check_move_target(self, dst):
        if self.move_target_open and self.move_target_open(dst):
            raise OSError(t('explorer.move_open', path=dst))

    def retarget_editing_file(self, old, new):
        mapped = map_local_path(self._editing_file, old, new or old)
        if mapped:
            self._editing_file = mapped if new else None

    def _handle_drop_move(self, paths, target):
        paths = _outermost_paths(map(os.path.abspath, paths))
        if not paths:
            return
        label = self._operation_label("explorer.move_here", [os.path.basename(p) for p in paths])
        versions = explorer_clipboard.capture_versions([("local", p) for p in paths])
        target = Path(target).resolve()
        try:
            identity = _directory_id(target)
        except OSError as exc:
            self.operations.record(label, t("explorer.error"), str(exc))
            QMessageBox.warning(self, t("explorer.error"), str(exc))
            return
        self.operations.submit(label, lambda: self._run_drop_move(label, paths, versions, target, identity))

    def _run_drop_move(self, label, paths, versions, target, identity):
        moved, errors = [], []
        for src in paths:
            path = Path(src)
            if path.parent.resolve() == target:
                continue
            try:
                _verify_directory(target, identity)
                if _entry_version(src) != versions[src]:
                    raise OSError(t("editor.file_changed_title") + " " + src)
                if not path.is_symlink() and path.is_dir() and target.is_relative_to(path.resolve()):
                    raise OSError(t("explorer.move_inside"))
                name = explorer_clipboard.next_free_name(
                    path.name, lambda name: os.path.lexists(target / name), max_utf8_bytes=255)
                dst = str(target / name)
                self._check_move_target(dst)
                origin = _directory_id(path.parent)
                destination = _directory_id(target)
                moved.append((src, dst, self._rename_entry(src, dst), origin, destination))
                self.file_renamed.emit(src, dst)
            except OSError as exc:
                errors.append(f"{src}: {exc}")
        if moved or errors:
            self.operations.record(label, t("explorer.error" if errors else "transfer.state_done"),
                                   "\n".join([str(target), *errors[:100]]))
        if moved:
            self._redo_history.clear()
            self._move_history.append(moved)
            self._select_destinations([entry[1] for entry in moved])
        if errors:
            QMessageBox.warning(self, t("explorer.error"), "\n".join(errors))

    def _undo_drop_move(self):
        self._replay_moves(self._move_history, self._redo_history)

    def _redo_drop_move(self):
        self._replay_moves(self._redo_history, self._move_history)

    def _replay_moves(self, history, opposite):
        if not history or self._pending_local_request is not None or self._active_transfer_job() is not None:
            return
        remaining, errors, done = [], [], []
        for entry in reversed(history.pop()):
            src, dst, original, origin, destination = entry
            try:
                _verify_directory(os.path.dirname(src), origin)
                _verify_directory(os.path.dirname(dst), destination)
                try:
                    current = os.lstat(dst)
                except FileNotFoundError as exc:
                    errors.append(f"{dst}: {exc}")
                    continue
                if (not os.path.samestat(current, original) or
                        current.st_mtime_ns != original.st_mtime_ns or
                        current.st_size != original.st_size or
                        getattr(original, "st_birthtime", None) != getattr(current, "st_birthtime", None)):
                    errors.append(f"{dst}: {t('explorer.move_replaced')}")
                    continue
                self._check_move_target(src)
                done.append((dst, src, self._rename_entry(dst, src), destination, origin))
                self.file_renamed.emit(dst, src)
            except OSError as exc:
                remaining.append(entry)
                errors.append(f"{dst}: {exc}")
        if remaining:
            history.append(list(reversed(remaining)))
        if done:
            opposite.append(done)
            self._select_destinations([entry[1] for entry in done])
        if errors:
            QMessageBox.warning(self, t("explorer.error"), "\n".join(errors))

    def _handle_drop_copy(self, src_paths: list, target_dir: str):
        # Share conflict handling, source checks, pause and retries with paste.
        self._clipboard_paste_into(target_dir, items=[("local", p) for p in _outermost_paths(src_paths)],
                                   drop=True)

    def _restore_tree_root_after_load(self, _path):
        # A queued listing of the parent can remove a newly created directory's
        # temporary index before its own listing arrives. Rebind the view once
        # the directory worker supplies its final index.
        if self.tree_view.rootIndex().isValid() or not self.model.rootPath():
            return
        root = self._proxy.mapFromSource(self.model.index(self._current_path))
        if root.isValid():
            self.tree_view.setRootIndex(root)

    def _sync_directory_history(self):
        self.back_dir_button.setEnabled(bool(self._back_dirs))
        self.forward_dir_button.setEnabled(bool(self._forward_dirs))

    def _navigate_history(self, forward):
        source, opposite = self._forward_dirs, self._back_dirs
        if not forward:
            source, opposite = opposite, source
        while source:
            path = source.pop()
            if path != self._current_path and os.path.isdir(path):
                opposite.append(self._current_path)
                self.set_root_path(path, navigating=True)
                return
        self._sync_directory_history()

    def set_root_path(self, path: str, *, navigating=False):
        """设置根目录（路径未变时跳过，避免重复扫描目录）"""
        if path and os.path.isdir(path):
            if path == self._current_path and self.model.rootPath() == path:
                # 路径未变，无需重新加载
                return
            self._refresh_scroll = None
            self._reveal_index = None
            self._refresh_after_edit = False
            if not navigating and self.model.rootPath() and self._current_path != path:
                self._back_dirs.append(self._current_path)
                self._forward_dirs.clear()
            self._sync_directory_history()
            self._current_path = path
            self.project_filters = self._load_project_filters(app_config.read_config(), path)
            self._proxy.project_filters = self.project_filters
            self._sync_up_button()
            self._sync_path_edit()
            self.model.setRootPath(path)
            self._proxy.invalidateFilter()
            self.tree_view.setRootIndex(self._proxy.mapFromSource(self.model.index(path)))
            # 切换了根 → 重置自动刷新基线
            self._auto_refresh_fingerprints.clear()
            # 换了目录 → 退出可能正在进行的搜索（结果属于旧根目录）
            if hasattr(self, 'search_edit') and self.search_edit.text():
                self.search_edit.clear()

    def prewarm(self, path: str = None):
        """在空闲时载入根目录，供首次打开面板时使用。"""
        try:
            target = path or self._current_path
            if target and os.path.isdir(target):
                self.set_root_path(target)
        except Exception:
            logger.debug("prewarm: suppressed exception", exc_info=True)

    def refresh(self):
        """刷新文件树（强制全量重扫，保留展开/选中状态）。

        QFileSystemModel 对抓取过的目录节点做永久缓存：以前用的
        setRootPath("") → setRootPath(current) 技巧只会重新枚举根目录本身，
        已展开子目录里被 watcher 漏掉的变更（FSEvents 丢事件、网络卷上
        远端写入无事件等）连 fetchMore 都补不回来。Qt 没有公开的强制
        刷新 API，唯一可靠的方式是重建模型。"""
        if self.tree_view.state() == QAbstractItemView.State.EditingState:
            self._refresh_after_edit = True
            return
        self._refresh_after_edit = False
        current = self._current_path
        expanded = self._expanded_dir_paths()
        selection = self.tree_view.selectionModel()
        selected_paths = [self._proxy.filePath(i) for i in selection.selectedRows()]
        idx = self.tree_view.currentIndex()
        current_item = self._proxy.filePath(idx) if idx.isValid() else None
        bar = self.tree_view.verticalScrollBar()
        if self._refresh_scroll:
            top_path, old_value, _ = self._refresh_scroll
        else:
            old_value = bar.value()
            top = self.tree_view.indexAt(QPoint(self.tree_view.viewport().width() // 2, 0))
            top_path = self._proxy.filePath(top) if top.isValid() else None

        old_model = self.model
        self.model = FilteredFileSystemModel(self)
        self.model.hidden_color = self.tree_view.mark_color
        self.model.setFilter(self._build_filter())
        self.model.setReadOnly(False)
        self.model.setRootPath("")
        self.model.fileRenamed.connect(self._on_model_file_renamed)
        self.model.directoryLoaded.connect(self._restore_tree_root_after_load)
        waiting_dirs = {os.path.normcase(os.path.normpath(current))}
        if old_value:
            # The directory workers populate the new model asynchronously.
            self._refresh_scroll = (top_path, old_value, waiting_dirs)
            self.model.directoryLoaded.connect(
                self._restore_refresh_scroll, Qt.ConnectionType.QueuedConnection)
        self._proxy.setSourceModel(self.model)
        old_model.deleteLater()

        self.model.setRootPath(current)
        self.tree_view.setRootIndex(self._proxy.mapFromSource(self.model.index(current)))
        # 换源模型会重置表头，重新只留文件名列
        for col in (1, 2, 3):
            self.tree_view.hideColumn(col)
        self._apply_sort()

        # 恢复展开状态：由浅到深，父目录先展开。index(path) 会按需建节点，
        # 目录内容随 fetchMore 异步装载，行到位后自动显示在已展开的节点下。
        for p in sorted(expanded, key=len):
            if os.path.isdir(p):
                pi = self._proxy.mapFromSource(self.model.index(p))
                if pi.isValid():
                    if old_value:
                        waiting_dirs.add(os.path.normcase(os.path.normpath(p)))
                    self.tree_view.expand(pi)
        flags = QItemSelectionModel.SelectionFlag
        for path in selected_paths:
            idx = self._proxy.mapFromSource(self.model.index(path))
            if idx.isValid():
                selection.select(idx, flags.Select | flags.Rows)
        if current_item:
            idx = self._proxy.mapFromSource(self.model.index(current_item))
            if idx.isValid():
                selection.setCurrentIndex(idx, flags.NoUpdate)
        self._auto_refresh_fingerprints.clear()

    def _on_rename_editor_closed(self):
        if self._refresh_after_edit:
            QTimer.singleShot(0, self._finish_deferred_refresh)

    def _finish_deferred_refresh(self):
        if self._refresh_after_edit:
            self.refresh()

    def _restore_refresh_scroll(self, directory):
        if not self._refresh_scroll or self.sender() is not self.model:
            return
        path, value, waiting = self._refresh_scroll
        waiting.discard(os.path.normcase(os.path.normpath(directory)))
        if waiting:
            return
        self._refresh_scroll = None
        # Apply the filesystem model's pending sort before resolving the row.
        self._apply_sort()
        idx = self._proxy.mapFromSource(self.model.index(path)) if path else QModelIndex()
        if idx.isValid():
            self.tree_view.scrollTo(idx, QAbstractItemView.ScrollHint.PositionAtTop)
        else:
            self.tree_view.verticalScrollBar().setValue(value)

    def _expanded_dir_paths(self, limit: int = 512) -> list:
        """收集树里当前已展开的目录路径（只走已展开分支，数量有限、开销小）。"""
        paths: list[str] = []
        stack = [self.tree_view.rootIndex()]
        while stack and len(paths) < limit:
            parent = stack.pop()
            for r in range(self._proxy.rowCount(parent)):
                child = self._proxy.index(r, 0, parent)
                if child.isValid() and self.tree_view.isExpanded(child):
                    p = self._proxy.filePath(child)
                    if p:
                        paths.append(p)
                        stack.append(child)
        return paths

    # ---------- 文件搜索（递归、多关键词组合） ----------

    @property
    def _search_gen(self):
        return self._local_search.generation

    def _on_search_text_changed(self, _text: str):
        """输入变化：空 → 立即退出搜索；非空 → 防抖后发起后台搜索。"""
        self._reveal_index = None
        # 每次输入都让上一轮后台结果作废
        self._local_search.invalidate()
        if not self.search_edit.text().strip():
            self._search_timer.stop()
            self._exit_search()
            return
        self.tree_view.hide()
        self.search_results.show_pending()
        self._search_timer.start()

    def _on_search_mode_toggled(self, checked: bool):
        """切换文件名 / 文件内容搜索：更新按钮与占位文案，并按新模式重搜。"""
        self._search_mode = 'content' if checked else 'name'
        self._translate_search_mode()
        # Preserve the query and rerun only when its search mode changes.
        self._on_search_text_changed(self.search_edit.text())

    def _translate_search_mode(self):
        if self._search_mode == 'content':
            self.search_mode_btn.setText("≡")
            self.search_mode_btn.setToolTip(t("search.mode_content"))
            self.search_edit.setPlaceholderText(t("search.placeholder_content"))
        else:
            self.search_mode_btn.setText("Aa")
            self.search_mode_btn.setToolTip(t("search.mode_filename"))
            self.search_edit.setPlaceholderText(t("search.placeholder"))

    def _exit_search(self):
        """退出搜索态：隐藏结果列表，恢复正常文件树。"""
        self.search_results.setVisible(False)
        self.search_results.clear()
        self.tree_view.setVisible(True)

    def _start_search(self):
        """防抖结束 → 在后台线程递归扫描当前根目录。"""
        query = self.search_edit.text().strip()
        if not query:
            self._exit_search()
            return
        mode = self._search_mode
        if mode == 'name':
            tokens = parse_search_tokens(query)
            if not tokens:
                self._exit_search()
                return
        # 每次发起都占一个唯一 generation，避免重复调用时两个后台线程同 gen 并行
        gen = self._local_search.invalidate()
        root = self._current_path
        show_hidden = self._show_hidden

        if mode == 'content':
            target = self._run_content_search
            args = (gen, root, query, show_hidden)
        else:
            target = self._run_search
            args = (gen, root, tokens, show_hidden)
        t_thread = threading.Thread(target=target, args=args, daemon=True)
        t_thread.start()

    def _excluded_name(self, name):
        return ((self._hide_junk and _DotFileProxy.is_junk(name))
                or any(fnmatchcase(name, pattern) for pattern in self.project_filters))

    def _publish_search_results(self, gen, rows, truncated):
        if gen == self._search_gen:
            try:
                self._search_result_signal.emit(gen, rows, truncated)
            except RuntimeError:
                if not sip.isdeleted(self):
                    raise

    def _run_search(self, gen: int, root: str, tokens: list, show_hidden: bool):
        """后台线程：os.walk 递归匹配，命中/已扫描达到上限即停。"""
        results = []
        scanned = 0
        truncated = False
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                if gen != self._search_gen:
                    return  # 查询已变化，丢弃本轮
                # 可见目录：隐藏开关决定是否包含点开头目录（仍可被名字匹配/展示）。
                # 注意要做成独立列表 —— 下面 dirnames[:] 原地裁剪不能反过来影响它，
                # 否则 .git/target 这类被剔除递归的目录连名字都匹配不到了。
                visible_dirs = (list(dirnames) if show_hidden
                                else [d for d in dirnames if not _hidden_entry(dirpath, d)])
                # 但递归时再剔除重型/缓存目录（.git/.m2/target/node_modules…），
                # 避免在 Maven/Node 仓库里把扫描预算耗尽却找不到东西。
                visible_dirs = [d for d in visible_dirs if not self._excluded_name(d)]
                filenames = [f for f in filenames if not self._excluded_name(f)]
                dirnames[:] = [d for d in visible_dirs
                               if d not in self._SEARCH_SKIP_DIRS]
                # 分别遍历目录/文件，避免 `name in dirnames` 的 O(n²) 成员判断
                for is_dir, names in ((True, visible_dirs), (False, filenames)):
                    for name in names:
                        if not show_hidden and name.startswith('.'):
                            continue
                        scanned += 1
                        if name_matches_tokens(name, tokens):
                            abs_path = os.path.join(dirpath, name)
                            if not show_hidden and not is_dir and _hidden_entry(dirpath, name):
                                continue
                            rel = os.path.relpath(abs_path, root)
                            # 统一为 5 元组 (abs, is_dir, rel, line_no, preview)，
                            # 文件名命中没有行号/预览，用 None 占位。
                            results.append((abs_path, is_dir, rel, None, None))
                            if len(results) >= self._SEARCH_MAX_RESULTS:
                                truncated = True
                                break
                        if scanned >= self._SEARCH_MAX_SCANNED:
                            truncated = True
                            break
                    if truncated:
                        break
                if truncated:
                    break
        except Exception:
            # 意外错误不能静默——否则搜索出错和"真的没命中"在 UI 上无法区分
            logger.exception("filename search failed under %s", root)
        self._publish_search_results(gen, results, truncated)

    # ---------- 内容搜索（在文件正文中查找，类似 grep） ----------

    def _run_content_search(self, gen: int, root: str, query: str, show_hidden: bool):
        """后台线程入口：优先用 ripgrep（快、自动跳过二进制），缺失则纯 Python 回退。
        query 支持空格分隔的多关键词：同一行需包含全部关键词（AND，忽略顺序/大小写）。"""
        tokens = parse_search_tokens(query)  # 已小写化、去重
        if not tokens:
            self._publish_search_results(gen, [], False)
            return
        rg = shutil.which('rg')
        if rg:
            ok = self._run_content_search_rg(gen, root, tokens, show_hidden, rg)
            if ok:
                return
            # rg 启动失败 / 不支持 PCRE2 → 回退纯 Python
        self._run_content_search_py(gen, root, tokens, show_hidden)

    def _run_content_search_rg(self, gen, root, tokens, show_hidden, rg) -> bool:
        """用 ripgrep 忽略大小写地搜内容；流式读取以便随时中断。
        单关键词走固定字符串；多关键词用 PCRE2 前瞻实现"同行包含全部词"。
        返回 False 表示进程没能启动/出错，调用方应回退到纯 Python。"""
        results = []
        truncated = False
        # --null：文件名后跟 NUL 分隔，避免路径里的冒号干扰解析（Windows C:\ 等）
        cmd = [
            rg, '--line-number', '--no-heading', '--color', 'never', '--null',
            '--ignore-case',
            '--max-columns', str(self._CONTENT_PREVIEW_LEN), '--max-columns-preview',
            '--max-count', str(self._CONTENT_MAX_PER_FILE),
        ]
        if len(tokens) == 1:
            cmd.append('--fixed-strings')
            pattern = tokens[0]
        else:
            # 多关键词：用前瞻把每个词都要求出现在同一行（顺序无关），再用 .* 形成实际匹配。
            # --ignore-case 已处理大小写，故不再加 (?i)；re.escape 让关键词按字面量匹配。
            cmd.append('--pcre2')
            pattern = ''.join(f'(?=.*{re.escape(tok)})' for tok in tokens) + '.*'
        if show_hidden:
            # 显示隐藏文件时也搜隐藏文件、无视 .gitignore，但仍要排除重型目录，
            # 否则 rg 会一头扎进 .git/.m2/target，慢且全是噪音。
            cmd += ['--hidden', '--no-ignore']
        for directory in self._SEARCH_SKIP_DIRS:
            cmd += ['-g', f'!**/{directory}/**']
        for excluded in self.project_filters:
            # Only push down patterns with identical fnmatch and rg syntax.
            # Braces, character classes and backslashes differ between engines.
            if re.fullmatch(r'[\w. *?-]+', excluded):
                cmd += ['-g', '!' + excluded]
        # Exclusions apply below the chosen root, even when one of its
        # ancestors itself has a name such as "build".
        cmd += ['--', pattern, '.']
        try:
            proc = subprocess.Popen(
                cmd, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except Exception:
            logger.debug("_run_content_search_rg: rg unavailable", exc_info=True)
            return False
        try:
            if not self._local_search.attach(gen, proc):
                proc.kill()
                return True
            previous_file = None
            omit_file = False
            for parsed in self._iter_rg_matches(proc.stdout, root):
                if gen != self._search_gen:
                    proc.kill()
                    return True  # 查询已变化，丢弃本轮（不再回退）
                if parsed[0] != previous_file:
                    previous_file = parsed[0]
                    directory = root
                    omit_file = False
                    for part in Path(parsed[2]).parts:
                        if self._excluded_name(part) or (not show_hidden and _hidden_entry(directory, part)):
                            omit_file = True
                            break
                        directory = os.path.join(directory, part)
                if omit_file:
                    continue
                results.append(parsed)
                if len(results) >= self._SEARCH_MAX_RESULTS:
                    truncated = True
                    proc.kill()
                    break
        except Exception:
            proc.kill()
            return False  # rg 读取异常 → 回退纯 Python
        finally:
            proc.stdout.close()
            proc.wait()
            self._local_search.detach(proc)
        # rg 退出码：0=有命中，1=无命中（均正常），>=2 表示出错（如旧版本不识别参数）。
        # 出错且未截断时回退纯 Python，避免静默地把「报错」显示成「无结果」。
        if not truncated and (proc.returncode or 0) >= 2:
            return False
        self._publish_search_results(gen, results, truncated)
        return True

    def _iter_rg_matches(self, stream, root):
        """A NUL ends the filename, including any literal newlines in it."""
        prefix = bytearray()
        for line in stream:
            name, nul, rest = line.partition(b'\0')
            if not nul:
                prefix.extend(name)
                continue
            abs_path = os.path.normpath(os.path.join(root, os.fsdecode(bytes(prefix) + name)))
            prefix.clear()
            number, colon, content = rest.partition(b':')
            if not colon or not number.isdigit():
                continue
            preview = content.decode('utf-8', errors='replace').strip()[:self._CONTENT_PREVIEW_LEN]
            try:
                rel = os.path.relpath(abs_path, root)
            except ValueError:
                rel = abs_path
            yield abs_path, False, rel, int(number), preview

    def _run_content_search_py(self, gen, root, tokens, show_hidden):
        """纯 Python 回退：逐文件逐行查找，跳过二进制/超大文件与噪音目录。
        tokens 为已小写化的关键词列表，命中要求同一行包含全部关键词（AND）。"""
        results = []
        truncated = False
        files_scanned = 0
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                if gen != self._search_gen:
                    return
                if not show_hidden:
                    dirnames[:] = [d for d in dirnames if not _hidden_entry(dirpath, d)]
                # 始终跳过 .git / .m2 / node_modules 等大型目录，避免纯 Python 扫描卡死
                dirnames[:] = [d for d in dirnames if d not in self._SEARCH_SKIP_DIRS and not self._excluded_name(d)]
                for name in filenames:
                    if not show_hidden and _hidden_entry(dirpath, name):
                        continue
                    if self._excluded_name(name) or os.path.splitext(name)[1].lower() in self._CONTENT_SKIP_EXT:
                        continue
                    # 读取文件数兜底：极端情况下（巨量纯文本）也能在有限时间内收尾
                    files_scanned += 1
                    if files_scanned > self._CONTENT_MAX_FILES:
                        truncated = True
                        break
                    abs_path = os.path.join(dirpath, name)
                    try:
                        if os.path.getsize(abs_path) > self._CONTENT_MAX_FILE_BYTES:
                            continue
                    except OSError:
                        continue
                    # 快速二进制判定：头部含 NUL 字节则跳过
                    try:
                        with open(abs_path, 'rb') as bf:
                            if b'\0' in bf.read(2048):
                                continue
                    except OSError:
                        continue
                    rel = os.path.relpath(abs_path, root)
                    per_file = 0
                    try:
                        with open(abs_path, 'r', encoding='utf-8', errors='ignore') as f:
                            for line_no, text_line in enumerate(f, 1):
                                if gen != self._search_gen:
                                    return
                                low = text_line.lower()
                                if all(tok in low for tok in tokens):
                                    preview = text_line.strip()[:self._CONTENT_PREVIEW_LEN]
                                    results.append((abs_path, False, rel, line_no, preview))
                                    per_file += 1
                                    if len(results) >= self._SEARCH_MAX_RESULTS:
                                        truncated = True
                                        break
                                    if per_file >= self._CONTENT_MAX_PER_FILE:
                                        break
                    except (OSError, UnicodeError):
                        continue
                    if truncated:
                        break
                if truncated:
                    break
        except Exception:
            # 意外错误不能静默——否则搜索出错和"真的没命中"在 UI 上无法区分
            logger.exception("content search failed under %s", root)
        self._publish_search_results(gen, results, truncated)

    def _on_search_results(self, gen: int, results: list, truncated: bool):
        """回到 UI 线程：把命中项填进结果列表。"""
        if gen != self._search_gen:
            return  # 过期结果
        self.search_results.clear()
        if not results:
            message = t("search.incomplete", count=0) if truncated else t("search.no_results")
            empty = QListWidgetItem(message)
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.search_results.addItem(empty)
            return
        # 文件夹在前，再按相对路径排序；内容命中再按行号排序，观感稳定
        results.sort(key=lambda r: (not r[1], r[2].lower(), r[3] or 0))
        for abs_path, is_dir, rel, line_no, preview in results:
            if line_no is None:
                # 文件名/文件夹命中
                icon = "📁  " if is_dir else "📄  "
                item = QListWidgetItem(icon + rel)
                item.setToolTip(abs_path)
            else:
                # 内容命中：展示「相对路径:行号  命中行预览」
                item = QListWidgetItem(f"{rel}:{line_no}    {preview}")
                item.setToolTip(f"{abs_path}:{line_no}")
            item.setData(Qt.ItemDataRole.UserRole, (abs_path, is_dir, line_no))
            self.search_results.addItem(item)
        if truncated:
            note = QListWidgetItem(
                t("search.truncated", count=len(results)))
            note.setFlags(Qt.ItemFlag.NoItemFlags)
            self.search_results.addItem(note)

    def _show_search_result_menu(self, pos):
        item = self.search_results.itemAt(pos)
        data = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not data or data[1]:
            return
        path = data[0]
        menu = QMenu()
        menu.setStyleSheet(self._menu_qss())
        action = menu.addAction(_default_app_label())
        if menu.exec(self.search_results.viewport().mapToGlobal(pos)) is action:
            self._open_file(path)

    def _new_folder_from_result(self, data):
        target = self._current_path
        if data:
            path, is_dir = data[:2]
            target = path if is_dir else os.path.dirname(path)
        self.search_edit.clear()
        self.tree_view.setFocus()
        self._new_folder(target)

    def _preview_search_result(self, item):
        if not self.single_preview or QApplication.keyboardModifiers() != Qt.KeyboardModifier.NoModifier:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if data and not data[1] and self._editor_can_display(data[0]):
            self.file_preview_requested.emit(data[0], data[2] or 0)
            self.search_results.setFocus(Qt.FocusReason.MouseFocusReason)

    def _open_search_result(self, item: QListWidgetItem):
        """双击搜索结果：文件 → 打开；文件夹 → 退出搜索并在树里定位展开。"""
        data = item.data(Qt.ItemDataRole.UserRole)
        if not data:
            return
        abs_path, is_dir = data[0], data[1]
        if is_dir:
            # 不改变根目录（否则会与工具栏目录脱节且无法返回），
            # 而是退出搜索、在原有文件树里定位并展开该文件夹。
            self.search_edit.clear()  # 触发 _exit_search
            idx = self._proxy.mapFromSource(self.model.index(abs_path))
            if idx.isValid():
                self.tree_view.setCurrentIndex(idx)
                self.tree_view.scrollTo(
                    idx, QAbstractItemView.ScrollHint.PositionAtCenter)
                self.tree_view.expand(idx)
        elif os.path.isfile(abs_path):
            # 内容命中带行号 → 打开后跳到该行；文件名命中 line_no 为 None/0
            line_no = data[2] if len(data) > 2 and data[2] else 0
            # 文件名命中的可能是编辑器展示不了的二进制（如 xlsx）→ 系统打开
            # （内容命中必然是文本，嗅探自然放行）
            if not self._editor_can_display(abs_path):
                self._open_file(abs_path)
                return
            self.file_double_clicked.emit(abs_path)
            self.file_edit_requested.emit(abs_path, line_no)

    def _auto_refresh_tick(self):
        """60s 安全网：QFileSystemModel + FSEvents 已经处理大多数情况，
        这里对根目录 + 所有已展开目录做条目集合对比，任何一处变了才真正
        刷一次。无变化 = 几次 os.listdir，几乎零开销。

        某个目录第一次出现在检查范围（刚换根/刚展开/刚刷新过）只建基线
        不刷新——模型此刻刚读过盘，数据是新的。"""
        if not self.isVisible() or self._fingerprint_inflight:
            return
        root = self._current_path
        if not root or not os.path.isdir(root):
            return
        # listdir 在工作线程做：根目录挂在 SMB/NFS/sshfs 上时每次可到秒级，
        # 放 GUI 线程就是每分钟卡一下。路径列表在 GUI 线程收集，结果经信号回来
        paths = [root] + self._expanded_dir_paths(limit=64)
        self._fingerprint_inflight = True

        def scan(_paths=paths):
            fresh: dict = {}
            for path in _paths:
                try:
                    fresh[path] = frozenset(os.listdir(path))
                except OSError:
                    continue
            return fresh

        fut = self._local_executor().submit(scan)

        def done(f, _self=self):
            try:
                fresh = f.result()
            except Exception:
                fresh = None
            try:
                if not sip.isdeleted(_self):
                    _self._fingerprints_ready.emit(fresh)
            except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
                pass
        fut.add_done_callback(done)

    def _on_fingerprints_ready(self, fresh):
        """GUI 线程：拿工作线程算好的指纹与基线比对，变了才刷新。"""
        self._fingerprint_inflight = False
        if fresh is None:
            return
        old = self._auto_refresh_fingerprints
        changed = any(
            old.get(path) is not None and old[path] != names
            for path, names in fresh.items()
        )
        if changed:
            self.refresh()  # 内部保留展开/选中状态
        self._auto_refresh_fingerprints = fresh

    def apply_theme(self, theme: dict):
        """应用主题"""
        self.theme = theme
        self._update_style()

    def apply_language(self):
        """应用语言设置（刷新可翻译的 UI 文本）

        右键菜单每次创建时会调用 t() 获取最新翻译，无需在此处理；
        但常驻的搜索框 placeholder 需要在切换语言时更新。
        """
        self._translate_search_mode()
        self.path_edit.setPlaceholderText(t("explorer.path_placeholder"))
        for button, label, chord in ((self.back_dir_button, "editor.nav_back", "Ctrl+["),
                                     (self.forward_dir_button, "editor.nav_forward", "Ctrl+]")):
            button.setAccessibleName(t(label))
            shortcut = QKeySequence(chord).toString(QKeySequence.SequenceFormat.NativeText)
            button.setToolTip(f"{t(label)} ({shortcut})")
        self.operations.refresh()
        self._transfer_chip.setToolTip(t("transfer.reopen_tooltip"))
        shortcut = self._go_up_shortcut.key().toString(QKeySequence.SequenceFormat.NativeText)
        self.up_btn.setAccessibleName(t("explorer.go_up"))
        self.up_btn.setToolTip(f'{t("explorer.go_up")} ({shortcut})')
        self.home_btn.setAccessibleName(t("explorer.go_home"))
        self.home_btn.setToolTip(t("explorer.go_home"))

    def file_index_in_tree(self, path):
        """Only reveal files below the current root, respecting all filters."""
        if not os.path.isfile(path):
            return QModelIndex()
        index = self._proxy.mapFromSource(self.model.index(path))
        root = self.tree_view.rootIndex()
        parent = index.parent()
        while parent.isValid():
            if parent == root:
                return index
            parent = parent.parent()
        return QModelIndex()

    def reveal_file_index(self, index):
        self.search_edit.clear()
        self._refresh_scroll = None
        tree = self.tree_view
        tree._cancel_pending_rename()
        parents = []
        parent = index.parent()
        while parent.isValid() and parent != tree.rootIndex():
            parents.append(parent)
            parent = parent.parent()
        for parent in reversed(parents):
            tree.expand(parent)
        tree.setCurrentIndex(index)
        self._reveal_index = QPersistentModelIndex(index)
        tree.scrollTo(index, QAbstractItemView.ScrollHint.PositionAtCenter)
        tree.setFocus(Qt.FocusReason.OtherFocusReason)

    def _keep_reveal_visible(self):
        # Newly expanded directories load and sort after the initial scroll.
        if self._reveal_index is None:
            return
        tree = self.tree_view
        index = tree.currentIndex()
        if not index.isValid() or index != self._reveal_index:
            self._reveal_index = None
        elif not tree.viewport().rect().intersects(tree.visualRect(index)):
            tree.scrollTo(index, QAbstractItemView.ScrollHint.PositionAtCenter)

    def set_editing_file(self, file_path: str):
        """设置当前正在编辑的文件路径"""
        self._editing_file = file_path

    def clear_editing_file(self):
        """清除当前正在编辑的文件路径"""
        self._editing_file = None

    def _editor_can_display(self, file_path: str) -> bool:
        """Local HTML reports beyond the text limit open with their system handler."""
        if Path(file_path).suffix.lower() in ('.htm', '.html'):
            from file_editor import _MAX_TEXT_FILE_BYTES
            try:
                if os.path.getsize(file_path) > _MAX_TEXT_FILE_BYTES:
                    return False
            except OSError:
                pass  # Let the normal open path report a missing or unreadable file.
        return explorer_common.editor_can_display(file_path)

    def _on_double_click(self, index: QModelIndex):
        """双击事件处理"""
        if not index.isValid():
            return

        file_path = self._proxy.filePath(index)
        if os.path.isdir(file_path):
            if self._dblclick_enter:
                # 进到那一层去（换根）。注意：进去之后必须有路可回，
                # 见头部的「上一级」按钮 —— 否则用户就被困在里面了。
                self.set_root_path(file_path)
            else:
                # 默认：就地展开/收起，跟以前一样
                self.tree_view.setExpanded(index,
                                           not self.tree_view.isExpanded(index))
            return
        if os.path.isfile(file_path):
            if self._editor_can_display(file_path):
                # 发射信号请求在内置编辑器中打开（行号 0 = 不跳转）
                self.file_double_clicked.emit(file_path)
                self.file_edit_requested.emit(file_path, 0)
            else:
                # 编辑器展示不了的格式（Excel 等）→ 系统默认应用打开
                self._open_file(file_path)

    def _finish_external_open(self):
        # Query live state even if focus moved and Qt missed the key release.
        if QApplication.queryKeyboardModifiers() & Qt.KeyboardModifier.ShiftModifier:
            return
        self._external_open_timer.stop()
        _, path = self._pending_external_open
        self._pending_external_open = None
        self._open_file(path)

    def _open_file(self, file_path: str):
        """使用系统默认应用打开文件"""
        url = QUrl.fromLocalFile(file_path)
        if not QDesktopServices.openUrl(url):
            QMessageBox.warning(self, t("explorer.error"),
                                t("explorer.open_default_failed", name=os.path.basename(file_path)))

    def _open_for_editing(self, file_path: str):
        """使用编辑器打开文件进行查看/编辑"""
        # 尝试使用 VS Code 或 Cursor 打开
        if sys.platform == 'darwin':
            # macOS 上优先尝试 Cursor，然后 VS Code
            editors_to_try = [
                ('/Applications/Cursor.app/Contents/Resources/app/bin/cursor', 'cursor'),
                ('/usr/local/bin/cursor', 'cursor'),
                ('/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code', 'code'),
                ('/usr/local/bin/code', 'code'),
            ]
            for editor_path, _ in editors_to_try:
                if editor_path and os.path.exists(editor_path):
                    try:
                        subprocess.Popen([editor_path, file_path])
                        return
                    except Exception:
                        logger.debug("_open_for_editing: launch failed, trying next editor", exc_info=True)
                        continue
            # 尝试 which 查找
            for cmd in ['cursor', 'code']:
                cmd_path = shutil.which(cmd)
                if cmd_path:
                    try:
                        subprocess.Popen([cmd_path, file_path])
                        return
                    except Exception:
                        logger.debug("_open_for_editing: launch failed, trying next editor", exc_info=True)
                        continue
        else:
            # 其他平台尝试 cursor 或 code 命令
            for cmd in ['cursor', 'code']:
                cmd_path = shutil.which(cmd)
                if cmd_path:
                    try:
                        subprocess.Popen([cmd_path, file_path])
                        return
                    except Exception:
                        logger.debug("_open_for_editing: launch failed, trying next editor", exc_info=True)
                        continue
        # 如果都失败了，使用系统默认应用
        self._open_file(file_path)

    @staticmethod
    def _applescript_terminal_run(dir_path: str, command: str) -> str:
        """构造在 Terminal.app 执行 `cd <dir> && <command>` 的 AppleScript。

        安全：路径已由调用方用 shlex.quote 做 shell 引用，这里再对整条命令做
        AppleScript 字符串转义（反斜杠、双引号），双重防止恶意文件名注入命令。
        """
        shell_cmd = f"cd {shlex.quote(dir_path)} && {command}"
        esc = shell_cmd.replace('\\', '\\\\').replace('"', '\\"')
        return (
            'tell application "Terminal"\n'
            '    activate\n'
            f'    do script "{esc}"\n'
            'end tell'
        )

    def _run_file(self, file_path: str):
        """运行文件"""
        # 获取文件扩展名
        _, ext = os.path.splitext(file_path)
        ext = ext.lower()

        # 扩展名 → 解释器；其余走系统默认应用
        interp_map = {
            '.py': 'python3', '.sh': 'bash', '.bash': 'bash',
            '.js': 'node', '.mjs': 'node',
        }
        interp = interp_map.get(ext)
        if interp is None:
            self._open_file(file_path)
            return

        dir_path = os.path.dirname(file_path)
        try:
            if sys.platform == 'darwin':
                # 文件路径用 shlex.quote 引用，杜绝文件名内的引号/元字符注入
                command = f"{interp} {shlex.quote(file_path)}"
                script = self._applescript_terminal_run(dir_path, command)
                subprocess.Popen(['osascript', '-e', script])
            elif sys.platform == 'win32':
                # Windows 无 bash；.sh 退回系统默认应用
                if interp == 'bash':
                    self._open_file(file_path)
                else:
                    exe = 'python' if interp == 'python3' else interp
                    subprocess.Popen([exe, file_path], cwd=dir_path,
                                     creationflags=subprocess.CREATE_NEW_CONSOLE)
            else:
                # Linux：-e 接收命令字符串，对路径做 shell 引用
                subprocess.Popen(
                    ['x-terminal-emulator', '-e', f"{interp} {shlex.quote(file_path)}"],
                    cwd=dir_path,
                )
        except Exception as e:
            QMessageBox.warning(self, t("explorer.error"), t("explorer.run_failed", error=e))

    def _menu_qss(self) -> str:
        """右键菜单统一样式（文件树、面包屑路径菜单共用，跟随主题）"""
        return f"""
            QMenu {{
                background-color: {self.theme.get('bg_medium', '#16213e')};
                color: {self.theme.get('text', '#eaeaea')};
                border: 1px solid {self.theme.get('border', '#3d3d5c')};
                border-radius: 4px;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 6px 20px;
                border-radius: 3px;
            }}
            QMenu::item:selected {{
                background-color: {self.theme.get('accent', '#667eea')};
            }}
            QMenu::separator {{
                height: 1px;
                background-color: {self.theme.get('border', '#3d3d5c')};
                margin: 4px 10px;
            }}
        """

    def _add_favorite_action(self, menu, path: str, current: bool = False):
        """往菜单里加"添加到/从快捷方式移除"一项。current=True 用"当前目录"文案。"""
        name = os.path.basename(path.rstrip(os.sep)) or path
        if explorer_favorites.is_favorite(path):
            key = "explorer.favorite_remove_current" if current else "explorer.favorite_remove"
            act = menu.addAction(t(key, name=name))
            act.triggered.connect(
                lambda checked=False, p=path: self._toggle_favorite(p, add=False))
        else:
            key = "explorer.favorite_add_current" if current else "explorer.favorite_add"
            act = menu.addAction(t(key, name=name))
            act.triggered.connect(
                lambda checked=False, p=path: self._toggle_favorite(p, add=True))
        return act

    def _add_git_repository_action(self, menu, path):
        from git_manager import worktree_git_dir
        if worktree_git_dir(path):
            menu.addAction(t("git.open_repository"), lambda: self.open_git_repository.emit(path))

    def _build_path_context_menu(self, path: str) -> QMenu:
        """路径栏右键菜单：目录历史、收藏和复制路径。"""
        menu = QMenu(self)
        menu.setStyleSheet(self._menu_qss())
        for forward, label, chord, history in (
            (False, "editor.nav_back", "Ctrl+[", self._back_dirs),
            (True, "editor.nav_forward", "Ctrl+]", self._forward_dirs),
        ):
            shortcut = QKeySequence(chord).toString(QKeySequence.SequenceFormat.NativeText)
            action = menu.addAction(t(label) + "\t" + shortcut)
            action.setEnabled(bool(history))
            action.triggered.connect(lambda checked=False, f=forward: self._navigate_history(f))
        menu.addSeparator()
        self._add_git_repository_action(menu, path)
        self._add_favorite_action(menu, path)
        menu.addSeparator()
        copy_action = menu.addAction(t("explorer.copy_path"))
        copy_action.triggered.connect(lambda checked=False, p=path: self._copy_path(p))
        return menu

    def _show_path_context_menu(self, path: str, global_pos):
        menu = self._build_path_context_menu(path)
        menu.exec(global_pos)

    def _show_context_menu(self, position):
        """显示右键菜单"""
        menu = self._build_context_menu(position)
        menu.exec(QCursor.pos())

    def _build_context_menu(self, position) -> QMenu:
        """构造文件树右键菜单（不弹出，便于测试）。position 无效 = 空白处。"""
        index = self.tree_view.indexAt(position)

        menu = QMenu(self)
        menu.setStyleSheet(self._menu_qss())

        if index.isValid():
            file_path = self._proxy.filePath(index)
            is_dir = os.path.isdir(file_path)

            if is_dir:
                self._add_git_repository_action(menu, file_path)

            # 打开（编辑）
            if not is_dir:
                open_action = menu.addAction(t("explorer.open"))
                open_action.triggered.connect(lambda: self._open_for_editing(file_path))

                default_action = menu.addAction(_default_app_label())
                default_action.triggered.connect(lambda: self._open_file(file_path))

                # 运行（针对可执行脚本）
                _, ext = os.path.splitext(file_path)
                ext = ext.lower()
                if ext in ['.py', '.sh', '.bash', '.js', '.mjs']:
                    run_action = menu.addAction(t("explorer.run"))
                    run_action.triggered.connect(lambda: self._run_file(file_path))

                # 保存选项（仅当文件正在编辑时显示）
                if self._editing_file and os.path.normpath(file_path) == os.path.normpath(self._editing_file):
                    menu.addSeparator()
                    save_action = menu.addAction(t("explorer.save"))
                    save_action.triggered.connect(self.save_file_requested.emit)

                    save_as_action = menu.addAction(t("explorer.save_as"))
                    save_as_action.triggered.connect(self.save_file_as_requested.emit)

            menu.addSeparator()

            # 新建文件
            new_file_action = menu.addAction(t("explorer.new_file"))
            target_dir = file_path if is_dir else os.path.dirname(file_path)
            new_file_action.triggered.connect(lambda: self._new_file(target_dir))

            # 新建文件夹
            new_folder_action = menu.addAction(t("explorer.new_folder"))
            new_folder_action.triggered.connect(lambda: self._new_folder(target_dir))
            if is_dir:
                menu.addAction(t("explorer.new_sibling_folder"),
                               lambda: self._new_folder(os.path.dirname(file_path)))

            menu.addSeparator()

            # 重命名
            rename_action = menu.addAction(t("explorer.rename"))
            rename_action.triggered.connect(lambda: self._rename_item(file_path))

            # 删除：如果右键的对象在当前选中里，则删除整批选中；否则只删该项
            delete_paths = self._selection_paths_including(file_path)
            delete_action = menu.addAction(t("explorer.delete"))
            # 注意：triggered 会发出 checked(bool)，必须用第一个形参吃掉它，
            # 否则 paths 会被 False 覆盖 → _delete_paths(False) 报错、删除「没反应」。
            delete_action.triggered.connect(
                lambda checked=False, paths=delete_paths: self._delete_paths(paths)
            )

            menu.addSeparator()

            # 复制 / 剪切 / 粘贴（跨面板、跨窗口）
            copy_action = menu.addAction(t("explorer.copy"))
            copy_action.triggered.connect(lambda: self._clipboard_copy_selection(file_path))

            cut_action = menu.addAction(t("explorer.cut"))
            cut_action.triggered.connect(
                lambda: self._clipboard_copy_selection(file_path, cut=True))

            menu.addAction(t("explorer.info") + "\t" + QKeySequence("Ctrl+I").toString(
                QKeySequence.SequenceFormat.NativeText)).triggered.connect(lambda: self._show_file_info(file_path))
            menu.addAction(t("explorer.duplicate") + "\t" + QKeySequence("Ctrl+D").toString(
                QKeySequence.SequenceFormat.NativeText)).triggered.connect(lambda: self._duplicate_selection(file_path))
            if not is_dir and self._editor_can_display(file_path):
                menu.addAction(t("explorer.preview") + "\t" + QKeySequence("Space").toString(
                    QKeySequence.SequenceFormat.NativeText)).triggered.connect(lambda: self._preview_selection(file_path))

            paste_target = file_path if is_dir else os.path.dirname(file_path)
            self._add_paste_actions(menu, paste_target)

            menu.addSeparator()

            # 复制路径
            copy_path_action = menu.addAction(t("explorer.copy_path"))
            copy_path_action.triggered.connect(lambda: self._copy_selected_paths(file_path))

            # 复制相对路径
            copy_rel_path_action = menu.addAction(t("explorer.copy_relative_path"))
            copy_rel_path_action.triggered.connect(lambda: self._copy_relative_path(file_path))

            menu.addSeparator()

            # 快捷方式（收藏）：文件夹点了切换目录、文件点了在编辑器打开（见 ★ 下拉）
            self._add_favorite_action(menu, file_path)

            menu.addSeparator()

            # 在 Finder 中显示
            if sys.platform == 'darwin':
                reveal_action = menu.addAction(t("explorer.reveal_in_finder"))
                reveal_action.triggered.connect(lambda: self._reveal_in_finder(file_path))
            elif sys.platform == 'win32':
                reveal_action = menu.addAction(t("explorer.reveal_in_explorer"))
                reveal_action.triggered.connect(lambda: self._reveal_in_explorer(file_path))
            else:
                reveal_action = menu.addAction(t("explorer.reveal_in_file_manager"))
                reveal_action.triggered.connect(lambda: self._reveal_in_file_manager(file_path))

            menu.addSeparator()

            # 在编辑器中打开
            vscode_action = menu.addAction(t("explorer.open_in_vscode"))
            vscode_action.triggered.connect(lambda: self._open_in_editor(file_path, 'code'))

            cursor_action = menu.addAction(t("explorer.open_in_cursor"))
            cursor_action.triggered.connect(lambda: self._open_in_editor(file_path, 'cursor'))
        else:
            # 点击空白区域
            self._add_git_repository_action(menu, self._current_path)
            new_file_action = menu.addAction(t("explorer.new_file"))
            new_file_action.triggered.connect(lambda: self._new_file(self._current_path))

            new_folder_action = menu.addAction(t("explorer.new_folder"))
            new_folder_action.triggered.connect(lambda: self._new_folder(self._current_path))

            if explorer_clipboard.has_pastable():
                menu.addSeparator()
                self._add_paste_actions(menu, self._current_path)

            menu.addSeparator()

            # 当前目录本身不是树里的一项，收藏它的入口只能放在这里和面包屑上
            self._add_favorite_action(menu, self._current_path, current=True)

            copy_current_path_action = menu.addAction(t("explorer.copy_current_path"))
            copy_current_path_action.triggered.connect(
                lambda: self._copy_path(self._current_path)
            )

            open_folder_action = menu.addAction(t("explorer.open_current_folder"))
            open_folder_action.triggered.connect(
                lambda: self._open_folder(self._current_path)
            )

            menu.addSeparator()

            refresh_action = menu.addAction(t("explorer.refresh"))
            refresh_action.triggered.connect(self.refresh)

        return menu

    def _toggle_favorite(self, path: str, add: bool):
        """把文件/文件夹加入或移出快捷方式（收藏）。落盘即生效，跨窗口共享。"""
        if add:
            explorer_favorites.add(path)
        else:
            explorer_favorites.remove(path)
        self.favorites_changed.emit()

    def _new_file(self, target_dir: str):
        """创建新文件并直接在文件树里原地重命名（不弹窗）"""
        # 默认无扩展名：用户在原地重命名时自己决定后缀（不强加 .txt）
        file_path = self._unique_new_path(target_dir, "untitled", "")
        try:
            Path(file_path).touch()
        except Exception as e:
            QMessageBox.warning(self, t("explorer.error"), t("explorer.create_file_failed", error=e))
            return
        self._begin_inline_edit_for_new(target_dir, file_path)

    def _new_folder(self, target_dir: str):
        """创建新文件夹并直接在文件树里原地重命名（不弹窗）"""
        folder_path = self._unique_new_path(target_dir, t("explorer.default_folder_name"), "")
        try:
            os.makedirs(folder_path, exist_ok=False)
        except Exception as e:
            QMessageBox.warning(self, t("explorer.error"), t("explorer.create_folder_failed", error=e))
            return
        self._begin_inline_edit_for_new(target_dir, folder_path)

    @staticmethod
    def _unique_new_path(target_dir: str, base: str, ext: str) -> str:
        """在 target_dir 里生成一个不冲突的路径：base+ext，已存在则 base2/base3…+ext"""
        candidate = os.path.join(target_dir, base + ext)
        if not os.path.exists(candidate):
            return candidate
        i = 2
        while True:
            candidate = os.path.join(target_dir, f"{base}{i}{ext}")
            if not os.path.exists(candidate):
                return candidate
            i += 1

    def _begin_inline_edit_for_new(self, target_dir: str, new_path: str, _attempts: int = 0):
        """新建后进入原地重命名。QFileSystemModel 装载目录是异步的，所以这里轮询
        直到新条目在视图里排好版、编辑框真的打开为止。"""
        # 在子目录里新建 → 先展开父目录，新条目才会出现在视图里
        if os.path.normpath(target_dir) != os.path.normpath(self._current_path):
            parent_idx = self._proxy.mapFromSource(self.model.index(target_dir))
            if parent_idx.isValid():
                self.tree_view.expand(parent_idx)
        idx = self._proxy.mapFromSource(self.model.index(new_path))
        if idx.isValid():
            self.tree_view.setCurrentIndex(idx)
            self.tree_view.scrollTo(idx)
            # 仅当条目已在视图里排好版（visualRect 非空）才调用 edit，
            # 否则 edit 会失败并打日志，留给下一轮重试
            if not self.tree_view.visualRect(idx).isEmpty():
                self.tree_view.edit(idx)
                if self.tree_view.state() == QAbstractItemView.State.EditingState:
                    self._select_basename_in_editor()
                    return
        if _attempts < 60:
            root = self._current_path
            started_in_tree = self.tree_view.hasFocus()

            def retry():
                if sip.isdeleted(self) or self._current_path != root or not self.tree_view.isVisible():
                    return
                if started_in_tree and not self.tree_view.hasFocus():
                    return
                self._begin_inline_edit_for_new(target_dir, new_path, _attempts + 1)

            QTimer.singleShot(25, retry)

    def _select_basename_in_editor(self):
        """编辑框打开后，文件选中主名（不含扩展名），文件夹/无扩展名则全选 —— 仿 Finder。"""
        editor = QApplication.focusWidget()
        if not isinstance(editor, QLineEdit):
            return
        name = editor.text()
        base, ext = os.path.splitext(name)
        if ext and base:
            editor.setSelection(0, utf16_length(base))
        else:
            editor.selectAll()

    def _on_model_file_renamed(self, dir_path: str, old_name: str, new_name: str):
        """QFileSystemModel 原地改名成功 → 对外广播完整路径对。"""
        self.file_renamed.emit(os.path.join(dir_path, old_name),
                               os.path.join(dir_path, new_name))

    def _rename_item(self, file_path: str):
        """在文件树中原地重命名文件/文件夹（不弹窗）"""
        idx = self._proxy.mapFromSource(self.model.index(file_path))
        if not idx.isValid():
            return
        self.tree_view.setCurrentIndex(idx)
        self.tree_view.scrollTo(idx)
        self.tree_view.edit(idx)

    def _selection_paths_including(self, anchor_path: Optional[str]) -> list[str]:
        """右键菜单使用：如果 anchor_path 在当前选中里，返回所有选中路径；
        否则只返回 anchor_path 自己（用户点了一个未选中的项）。"""
        sel = self.tree_view.selectionModel()
        if sel is None:
            return [anchor_path] if anchor_path else []
        paths: list[str] = []
        seen = set()
        anchor_abs = os.path.abspath(anchor_path) if anchor_path else None
        anchor_in_selection = False
        for idx in sel.selectedIndexes():
            if idx.column() != 0:
                continue
            p = self._proxy.filePath(idx)
            if not p:
                continue
            ap = os.path.abspath(p)
            if ap in seen:
                continue
            seen.add(ap)
            paths.append(p)
            if anchor_abs and ap == anchor_abs:
                anchor_in_selection = True
        if not anchor_abs or anchor_in_selection and paths:
            return paths
        return [anchor_path]

    def _delete_item(self, file_path: str):
        """单项删除（保留以兼容已有调用方），转发到多项删除"""
        self._delete_paths([file_path])

    def _delete_paths(self, paths: list[str]):
        """删除一个或多个本地文件/文件夹，统一确认 + 批量执行。"""
        # 去重并过滤掉不存在的
        seen = set()
        valid: list[str] = []
        for p in paths:
            if not p:
                continue
            ap = os.path.abspath(p)
            if ap in seen or not os.path.lexists(p):
                continue
            seen.add(ap)
            valid.append(p)
        valid = _outermost_paths(valid)
        if not valid:
            return
        versions = explorer_clipboard.capture_versions([("local", p) for p in valid])

        if len(valid) == 1:
            p = valid[0]
            is_dir = os.path.isdir(p)
            item_type = t("explorer.folder") if is_dir else t("explorer.file")
            msg = t("explorer.confirm_delete_msg",
                    type=item_type, name=os.path.basename(p))
        else:
            msg = t("explorer.confirm_delete_many_msg", count=len(valid))

        reply = QMessageBox.question(
            self, t("explorer.confirm_delete_title"), msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
            action=t("notice.trash"), danger=True,
            paths=[os.path.abspath(p) for p in valid],
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # 整批删除在工作线程跑：macOS 上 Finder 一次 AppleScript 往返可能要
        # 几秒（未授权时还要先失败再回退），逐个在 GUI 线程跑就是整窗冻结
        def trash_checked():
            for path in valid:
                if _entry_version(path) != versions[path]:
                    raise OSError(t("editor.file_changed_title") + " " + path)
            return self._send_to_trash_batch(versions)

        fut = self._local_executor().submit(trash_checked)
        try:
            self._wait_future_with_progress([fut], ProgressText("explorer.delete"))
        except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
            pass
        if sip.isdeleted(self) or not fut.done() or fut.cancelled():
            return
        exc = fut.exception()
        errors: list[str] = [str(exc)] if exc is not None else list(fut.result())
        self.operations.record(self._operation_label("explorer.delete", [os.path.basename(p) for p in valid]),
                               t("explorer.error" if errors else "transfer.state_done"),
                               "\n".join(errors[:100] + valid[:100]))
        for p in valid:
            if not os.path.lexists(p):
                self.file_deleted.emit(p)

        self.refresh()
        if errors:
            QMessageBox.warning(
                self, t("explorer.error"),
                t("explorer.delete_failed", error="\n".join(errors)),
            )

    @staticmethod
    def _local_byte_counter(n_entries: int):
        """给 n 个并发的本地复制各发一个回调，把"进行中的字节"汇总进 live。

        _wait_future_with_progress 的 live 只认一个计数；并发条目各自记自己
        的进度，回调时重新求和写回，某条目完成被清零后下一次回调会把在途
        条目的数字补回来。
        """
        live = {"bytes": 0}
        inflight = [0] * max(1, n_entries)

        def make(i):
            def cb(total_so_far: int):
                inflight[i] = total_so_far
                live["bytes"] = sum(inflight)
            return cb
        return live, make

    def _local_executor(self) -> ThreadPoolExecutor:
        if self._local_pool is None:
            self._local_pool = ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="explorer-local")
            # 面板销毁后线程池不能悬着：C++ 对象没了 lambda 也不再引用 self，
            # 只抓住池对象本身，wait=False 让在途任务自然结束
            pool = self._local_pool
            try:
                self.destroyed.connect(lambda *_: pool.shutdown(wait=False))
            except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
                pass
        return self._local_pool

    def shutdown(self):
        """释放本地工作线程池（关窗/关面板时调用；幂等）。"""
        self._external_open_timer.stop()
        self._pending_external_open = None
        self._search_timer.stop()
        self._local_search.invalidate()
        self.operations.shutdown()
        job = self._active_transfer_job()
        if job is not None:
            job.cancel_local_tasks()
        if self._pending_local_request:
            self._pending_local_request.cancel()
        pool = self._local_pool
        if pool is not None:
            pool.shutdown(wait=False)
            self._local_pool = None

    def closeEvent(self, event):
        self.search_edit.clear()
        self.shutdown()
        super().closeEvent(event)

    @staticmethod
    def _applescript_trash_script(paths: list) -> str:
        """一条 AppleScript 把整批路径交给 Finder 丢进废纸篓。

        每个路径都转义反斜杠和双引号（路径里带这些字符时脚本会被截断）。
        """
        items = []
        for p in paths:
            escaped = p.replace("\\", "\\\\").replace('"', '\\"')
            items.append(f'(POSIX file "{escaped}") as alias')
        return (
            "set ps to {" + ", ".join(items) + "}\n"
            'tell application "Finder" to delete ps'
        )

    @classmethod
    def _macos_trash_via_finder(cls, paths: list) -> bool:
        """让 Finder 把一批路径移到废纸篓：N 个文件 = 一次 osascript 往返。
        成功返回 True，被拦截/失败返回 False。超时随批量放宽，防 Finder 卡死。
        """
        if not paths:
            return True
        script = cls._applescript_trash_script(list(paths))
        try:
            subprocess.run(
                ['osascript', '-e', script],
                check=True, capture_output=True,
                timeout=min(120, 20 + 2 * len(paths)),
            )
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            return False

    def _send_to_trash_batch(self, paths: list) -> list:
        """Prefer Finder for Put Back, never silently delete permanently."""
        errors = []
        versions = paths if isinstance(paths, dict) else explorer_clipboard.capture_versions(
            [("local", path) for path in paths])
        # Finder aliases can follow links. Trash links as entries instead.
        if sys.platform == 'darwin':
            regular = [p for p in paths if not os.path.islink(p)]
            if regular:
                self._macos_trash_via_finder(regular)
        for path in paths:
            if not os.path.lexists(path):
                continue
            try:
                # Finder may have completed even if AppleScript timed out.
                # Never trash a new occupant of a path in the original batch.
                if _entry_version(path) != versions[path]:
                    raise OSError(t("editor.file_changed_title") + " " + path)
                self._send_to_trash(path, try_finder=False)
            except OSError as e:
                errors.append(f"{os.path.basename(path)}: {e}")
        return errors

    def _send_to_trash(self, file_path: str, try_finder: bool = True):
        if try_finder and sys.platform == 'darwin' and not os.path.islink(file_path):
            version = _entry_version(file_path)
            self._macos_trash_via_finder([file_path])
            if not os.path.lexists(file_path):
                return
            if _entry_version(file_path) != version:
                raise OSError(t("editor.file_changed_title") + " " + file_path)
        entry = QFile(file_path)
        if not entry.moveToTrash():
            raise OSError(entry.errorString())

    # ---------- 跨面板复制 / 粘贴 ----------

    def _clipboard_copy_selection(self, fallback_path: str = None, cut: bool = False):
        """把当前选中的文件 / 文件夹放入跨面板剪贴板（同时写到系统剪贴板）。

        若 fallback_path 不在选中范围内，则只复制 fallback_path（右键单项）。
        cut=True 表示剪切：粘贴时移动而非复制。
        """
        paths = _outermost_paths(self._selection_paths_including(fallback_path))
        if not paths:
            return
        explorer_clipboard.set_items(
            [("local", p) for p in paths],
            push_local_paths=paths,
            cut=cut,
        )

    def _clipboard_paste_into(self, target_dir: str, *, items=None, move_mode=None, versions=None,
                              duplicate=False, retrying=False, target_id=None, drop=False):
        """把剪贴板里的项目粘贴到 target_dir。

        语义（与 Finder/VS Code 风格一致）：
        - 同目录复制自动加 "(N)" 序号尾缀，同目录移动跳过。
        - 跨文件夹 / 跨面板冲突 → 弹一次窗，三选一：覆盖 / 保留二者（加尾缀）/ 取消，
          可勾选 "对剩余冲突应用相同操作" 一次性处理多个文件。
        """
        from_clipboard = items is None
        items = list(explorer_clipboard.effective_items() if from_clipboard else items)
        if not items or not target_dir:
            return
        move_here = from_clipboard and move_mode is True
        if move_here and any(item[0] != "local" for item in items):
            return
        # 剪切（Cmd+X）→ 本地项按"移动"处理；粘贴后剪贴板一次性失效
        cut_token = explorer_clipboard.cut_token() if from_clipboard else None
        if move_mode is None:
            move_mode = cut_token is not None
        if move_mode:
            local = dict.fromkeys(_outermost_paths(it[1] for it in items if it[0] == "local"), True)
            items = [it for it in items if it[0] != "local" or local.pop(it[1], False)]
        if versions is None:
            versions = (explorer_clipboard.local_versions() if from_clipboard
                        else explorer_clipboard.capture_versions(items))
        label = self._operation_label("explorer.move_here" if move_mode else "explorer.copy",
                                      [self._clipboard_item_name(item) for item in items])
        try:
            target_abs = os.path.abspath(target_dir)
            if target_id is None:
                os.makedirs(target_abs, exist_ok=True)
                target_id = _directory_id(target_abs)
            else:
                _verify_directory(target_abs, target_id)
        except OSError as e:
            self.operations.record(label, t("explorer.error"), str(e))
            QMessageBox.warning(self, t("explorer.error"), t("explorer.paste_failed", error=e))
            return False

        return self.operations.submit(label, lambda: self._run_paste(
            label, target_abs, items, move_mode, versions, duplicate, retrying, target_id, drop))

    @staticmethod
    def _operation_label(key, names):
        return f"{t(key)} · {names[0]}" + (f" (+{len(names) - 1})" if len(names) > 1 else "")

    def _run_paste(self, label, target_abs, items, move_mode, versions, duplicate, retrying, target_id, drop):
        root_before = self._current_path
        confirmed = False
        target_dir = target_abs
        try:
            _verify_directory(target_abs, target_id)
        except OSError as exc:
            self.operations.record(label, t("explorer.error"), str(exc))
            QMessageBox.warning(self, t("explorer.error"), str(exc))
            return False
        errors: list[str] = []
        destinations = _LocalDestinations(
            target_abs, self._resolve_paste_conflict, [it[1] for it in items if it[0] == "local"])

        def retry_failed(rows):
            return self._clipboard_paste_into(
                target_abs, items=[items[row] for row in rows], move_mode=move_mode,
                versions=versions, duplicate=duplicate, retrying=True, target_id=target_id, drop=drop)

        # 一批粘贴 = 一个统一窗口：每个条目一行（等待 / 进行中 / 完成 / 失败），
        # 而不是逐条目、逐阶段各弹一个进度框（远端 → 本地那条路尤其明显）。
        first_version = versions.get(items[0][1])
        large_file = (first_version and stat.S_ISREG(first_version[2])
                      and first_version[3] >= explorer_resume.MIN_BYTES
                      and not (move_mode and first_version[0] == target_id[0]))
        job = self._begin_transfer_job(
            [self._clipboard_item_name(it) for it in items],
            header=ProgressText("explorer.pasting_into", dst=target_dir),
            retry_failed=retry_failed if retrying or large_file or len(items) > 1 or items[0][0] == 'remote' else None)

        if job is not None:
            self.operations.watch(job)

        moved = []
        completed_moves = set()
        published = []
        duplicate_plans = {}
        planned = {}

        def plan_local(src):
            if _entry_version(src) != versions.get(src):
                raise OSError(t("editor.file_changed_title") + " " + src)
            parent = os.path.dirname(os.path.abspath(src))
            origin = _directory_id(parent)
            destination = origin if duplicate else target_id
            planner = destinations
            if duplicate:
                if parent not in duplicate_plans:
                    duplicate_plans[parent] = _LocalDestinations(parent, self._resolve_paste_conflict, [])
                planner = duplicate_plans[parent]
            _verify_directory(planner.target, destination)
            return planner.plan(src, duplicate_in_place=not (move_mode or drop)), origin, destination

        batch_cancel = TransferCancellation()
        local_only = all(item[0] == "local" for item in items)
        prepared = {}
        if job is not None:
            job.force_canceled.connect(batch_cancel.cancel)
            if local_only:
                job.enable_local_pause(batch_cancel)
                # Resolve conflicts once, before reserving disk space. Keep each
                # destination version pinned across the scan and publication.
                pending = []
                for row, item in enumerate(items):
                    try:
                        planned[row] = plan_local(item[1])
                        if destinations.cancelled or job.was_canceled():
                            self.operations.record(label, t("transfer.state_skipped"), target_abs)
                            self._end_transfer_job(job)
                            return False
                        if planned[row][0] is not None:
                            pending.append((item[1], planned[row][0][0]))
                    except OSError as exc:
                        planned[row] = exc
                prep = self._local_executor().submit(
                    batch_cancel.wrap(_prepare_local_batch), pending, versions, target_abs,
                    target_id, move_mode, duplicate)
                self._wait_future_with_progress([prep], ProgressText("transfer.state_preparing"),
                                                tolerate_errors=True)
                if sip.isdeleted(self) or sip.isdeleted(job):
                    batch_cancel.cancel()
                    return False
                try:
                    prepared = prep.result()
                except (TransferCancelledError, CancelledError):
                    self.operations.record(label, t("transfer.state_skipped"), target_abs)
                    self._end_transfer_job(job)
                    return False
                except Exception as exc:
                    self.operations.record(label, t("explorer.error"), str(exc))
                    self._end_transfer_job(job)
                    QMessageBox.warning(self, t("explorer.error"), str(exc))
                    return False
        if local_only:
            self._pending_local_request = batch_cancel
            if job is None:
                self.destroyed.connect(batch_cancel.cancel)
        for row, it in enumerate(items):
            if sip.isdeleted(self) or (job is not None and sip.isdeleted(job)):
                batch_cancel.cancel()
                return False
            if batch_cancel.cancelled():
                break
            if job is not None and job.was_canceled():
                break
            kind = it[0]
            request = job.task_cancellation(row) if job is not None else None
            if request is not None and request.cancelled():
                job.finish_cancelled_row(row)
                continue
            if job is not None:
                job.set_active_rows([row])
            try:
                if kind == "local":
                    src = it[1]
                    source_version = versions.get(src)
                    if _entry_version(src) != source_version:
                        raise OSError(t("editor.file_changed_title") + " " + src)
                    if row in planned:
                        entry = planned[row]
                        if isinstance(entry, Exception):
                            raise entry
                        plan, origin, destination = entry
                    else:
                        plan, origin, destination = plan_local(src)
                    if destinations.cancelled:
                        break
                    if plan is None:
                        self._skip_job_row(job, row)
                        continue
                    dst, expected = plan
                    if request is not None and not local_only:
                        job.force_canceled.connect(request.cancel)
                    request = request or batch_cancel
                    direct = move_mode and source_version[0] == destination[0]
                    if move_mode:
                        self._check_move_target(dst)
                        if not confirmed and (expected is not None or not direct):
                            buttons = QMessageBox.StandardButton
                            if QMessageBox.question(self, t("explorer.move_here"),
                                                    t("explorer.move_no_undo"),
                                                    buttons.Yes | buttons.No, buttons.No) != buttons.Yes:
                                break
                            confirmed = True
                    size = prepared.get(src, 0)
                    if not direct and src not in prepared:
                        prep = self._local_executor().submit(request.wrap(local_entry_size), src)
                        self._wait_future_with_progress([prep], ProgressText("explorer.pasting"),
                                                        tolerate_errors=True)
                        if sip.isdeleted(self) or not prep.done() or prep.cancelled():
                            break
                        size = prep.result()
                    live, on_bytes = self._local_byte_counter(1)
                    fut = self._local_executor().submit(
                        request.wrap(copy_local_entry), src, dst, move_mode,
                        None if direct else on_bytes(0), expected, source_version, destination)
                    self._wait_future_with_progress(
                        [fut], ProgressText("explorer.pasting"), sizes=[size], live=live, tolerate_errors=True)
                    if not fut.done():
                        request.cancel()
                        break
                    if sip.isdeleted(self):
                        request.cancel()
                        return False
                    undo_entry = fut.result()
                    published.append(dst)
                    if move_mode:
                        completed_moves.add(src)
                        if undo_entry is not None:
                            moved.append((src, dst, undo_entry, origin, destination))
                        self.file_renamed.emit(src, dst)
                    self._finish_job_row(job, row)

                elif kind == "remote":
                    _, host_alias, remote_path, session = it
                    if session is None or not session.is_connected():
                        errors.append(f"{remote_path}: {t('remote.session_lost')}")
                        self._finish_job_row(job, row, t("remote.session_lost"))
                        continue
                    name = posixpath.basename(remote_path.rstrip("/")) or host_alias
                    dst = explorer_common.local_download_path(target_dir, name)
                    # 远端 → 本地，永远算 "跨文件夹"（不同存储）
                    conflict = "fail"
                    if os.path.lexists(dst):
                        decision = self._resolve_paste_conflict(name, destinations.sticky)
                        if decision is None:
                            break
                        action, sticky = decision
                        if sticky:
                            destinations.sticky = action
                        if action == "skip":
                            self._skip_job_row(job, row)
                            continue
                        conflict = action
                    self._download_remote_recursive(
                        session, remote_path, dst, label=ProgressText("explorer.pasting"),
                        conflict=conflict, request=request)
                    self._finish_job_row(job, row)
                else:
                    errors.append(f"Unknown clipboard item: {it!r}")
                    self._finish_job_row(job, row, f"Unknown clipboard item: {it!r}")
            except (TransferCancelledError, CancelledError):
                if job is not None and not sip.isdeleted(job):
                    job.finish_cancelled_row(row)
            except Exception as e:
                reason = str(e) or type(e).__name__
                errors.append(f"{self._clipboard_item_name(it)}: {reason}")
                self._finish_job_row(job, row, reason)

        if moved:
            self._move_history.append(moved)
        if sip.isdeleted(self):
            return False
        if self._pending_local_request is batch_cancel:
            self._pending_local_request = None
            if job is None:
                self.destroyed.disconnect(batch_cancel.cancel)
        summary = job if local_only and job is not None and not sip.isdeleted(job) else None
        failures = self._end_transfer_job(job)
        if summary is not None and not sip.isdeleted(summary) and self.isVisible():
            notify(self, summary.result_summary())
        status = t("transfer.state_done" if published else "transfer.state_skipped")
        if job is not None and not sip.isdeleted(job):
            status = job.result_summary()
        elif errors:
            status = t("explorer.error")
        self.operations.record(label, status, "\n".join([target_abs, *errors[:100], *published[:100]]))
        if completed_moves:
            self._redo_history.clear()
            retired = {path for path in versions if any(
                str(parent) in completed_moves for parent in Path(path).parents)}
            explorer_clipboard.retire_moves(versions, retired | completed_moves)
        # 失败已经逐行写在统一窗口里了，就不再叠一个弹窗；没有窗口
        # （单条目粘贴）或映射不上的错误仍照旧弹出来
        if errors and not failures:
            QMessageBox.warning(self, t("explorer.error"), "\n".join(errors))
        # QFileSystemModel watches local changes. Rebuilding it here forces
        # scrollTo to synchronously lay out a cold tree for the entire batch.
        if self._current_path != root_before:
            return
        if published and (move_mode or duplicate):
            self._select_destinations(published)
        elif not local_only or errors:
            self.refresh()

    def _resolve_paste_conflict(self, name: str, sticky: Optional[str]):
        """跨文件夹冲突时的三选一对话框（收敛到 explorer_common 单点维护）。"""
        return explorer_common.resolve_paste_conflict(self, name, sticky)

    def _copy_path(self, file_path: str):
        """复制完整路径到剪贴板"""
        clipboard = QApplication.clipboard()
        clipboard.setText(file_path)

    def _copy_relative_path(self, file_path: str):
        """复制相对路径到剪贴板"""
        try:
            rel_path = os.path.relpath(file_path, self._current_path)
            clipboard = QApplication.clipboard()
            clipboard.setText(rel_path)
        except ValueError:
            # 不同驱动器时，使用完整路径
            self._copy_path(file_path)

    def _reveal_in_finder(self, file_path: str):
        """在 Finder 中显示（macOS）"""
        subprocess.run(['open', '-R', file_path])

    def _reveal_in_explorer(self, file_path: str):
        """在资源管理器中显示（Windows）"""
        subprocess.run(['explorer', '/select,', file_path.replace('/', '\\')])

    def _reveal_in_file_manager(self, file_path: str):
        """在文件管理器中显示（Linux）"""
        folder = file_path if os.path.isdir(file_path) else os.path.dirname(file_path)
        subprocess.run(['xdg-open', folder])

    def _open_folder(self, folder_path: str):
        """在系统文件管理器中打开文件夹（不是 reveal/select 在父级里）"""
        if not os.path.isdir(folder_path):
            folder_path = os.path.dirname(folder_path)
        if sys.platform == 'darwin':
            subprocess.run(['open', folder_path])
        elif sys.platform == 'win32':
            subprocess.run(['explorer', folder_path.replace('/', '\\')])
        else:
            subprocess.run(['xdg-open', folder_path])

    def _open_in_editor(self, file_path: str, editor: str):
        """在指定编辑器中打开"""
        try:
            if editor == 'code':
                # VS Code
                if sys.platform == 'darwin':
                    # macOS 上尝试多种路径
                    paths_to_try = [
                        '/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code',
                        '/usr/local/bin/code',
                        shutil.which('code')
                    ]
                    for code_path in paths_to_try:
                        if code_path and os.path.exists(code_path):
                            subprocess.Popen([code_path, file_path])
                            return
                else:
                    subprocess.Popen(['code', file_path])
            elif editor == 'cursor':
                # Cursor
                if sys.platform == 'darwin':
                    paths_to_try = [
                        '/Applications/Cursor.app/Contents/Resources/app/bin/cursor',
                        '/usr/local/bin/cursor',
                        shutil.which('cursor')
                    ]
                    for cursor_path in paths_to_try:
                        if cursor_path and os.path.exists(cursor_path):
                            subprocess.Popen([cursor_path, file_path])
                            return
                else:
                    subprocess.Popen(['cursor', file_path])
        except Exception as e:
            QMessageBox.warning(self, t("explorer.error"), t("explorer.open_in_editor_failed", editor=editor, error=e))
