"""
Remote Explorer 面板 — VS Code Remote Explorer 风格的 SSH/SFTP 文件浏览器。

UI 有两个状态：
1) 主机列表（未连接）：列出 ~/.ssh/config 中的主机，点击 → 连接
2) 文件树（已连接）：懒加载的远程目录树，右键有文件操作菜单

文件打开走「下载到临时目录 → 用本地 FileEditorWidget 编辑 → 保存时上传回去」
的模式（透明对编辑器），UI 这边通过 file_open_requested 信号把
(host_config, remote_path, local_temp_path) 抛给主窗口。
"""
import atexit
import bisect
import copy
import os
import subprocess
import posixpath
import re
import shutil
import tempfile
import threading
import time
import uuid
import weakref
from collections import deque
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial, wraps
from typing import Optional

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFrame, QLabel, QPushButton,
    QListWidget, QListWidgetItem, QTreeWidget, QTreeWidgetItem, QMenu,
    QInputDialog, QStackedWidget, QFileDialog, QLineEdit,
    QApplication, QSizePolicy, QProgressBar, QProgressDialog, QStatusBar, QStyle, QStyledItemDelegate,
    QAbstractItemView, QDialog, QComboBox, QCheckBox, QDialogButtonBox, QScrollArea, QStyleOptionViewItem,
)
from message_box import MessageBox as QMessageBox
from PyQt6.QtCore import (Qt, pyqtSignal, QTimer, QMimeData, QUrl, QSize, QEvent, QEventLoop, QMetaObject,
                          QRectF, QItemSelectionModel, QThreadPool, QStandardPaths)
from PyQt6.QtGui import (QAction, QActionGroup, QCursor, QDrag, QShortcut,
                         QKeySequence, QDesktopServices, QIcon, QPainter,
                         QPen, QPixmap, QColor)
from PyQt6 import sip  # 用于检查 C++ 对象是否已被删除

from i18n import t
from remote_file_sync import RemoteFileSync
from ssh_process_io import TransferCancellation, TransferCancelledError, check_transfer_cancelled
from transfer_progress import ElidedLabel, FileProgressDialog, ProgressText
import explorer_clipboard
import explorer_common
import independent_forward
from explorer_common import _TransferRateTracker  # 共享的测速
from explorer_common import _BreadcrumbBar  # 与本地 Explorer 同款面包屑
import remote_bookmarks
import ssh_control
import ssh_keychain
import forward_diagnostics
from ssh_session import (
    HostConfig, RemoteEntry, SSHSession, parse_ssh_config, append_ssh_config_host,
    rename_ssh_config_host, remove_ssh_config_host, update_ssh_config_host,
    looks_like_password_prompt, is_login_password_prompt, INTERACTIVE_AUTH_TIMEOUT,
)
from git_widget import _make_git_tool_icon  # 复用统一风格的矢量线条图标
from utils import parse_search_tokens, name_matches_tokens, utf16_length
from widgets import suppress_popup_flash
import app_config
from app_logging import get_logger

logger = get_logger(__name__)

_upload_preparation = ThreadPoolExecutor(max_workers=2, thread_name_prefix='upload-preparation')


def _remote_host_key(session):
    host = getattr(session, 'host_config', None)
    return host.credential_key if isinstance(host, HostConfig) else None


def _same_remote_host(session, previous):
    previous_key = _remote_host_key(previous)
    return session is not None and (session is previous or (
        previous_key is not None and _remote_host_key(session) == previous_key))


def _upload_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _scan_upload_tree(path, *, collect=False, cancelled=lambda: False):
    """Count bytes and optionally collect the ordered SFTP directory plan."""
    entries = []
    total = 0

    def on_error(exc):
        if collect:
            raise exc

    for root, directories, files in os.walk(path, onerror=on_error):
        check_transfer_cancelled()
        if cancelled():
            return 0, []
        relative = os.path.relpath(root, path)
        if relative == '.':
            relative = ''
        if collect:
            for name in directories:
                check_transfer_cancelled()
                entries.append((None, os.path.join(relative, name), 0))
        for name in files:
            check_transfer_cancelled()
            if cancelled():
                return 0, []
            local = os.path.join(root, name)
            if not collect and os.path.islink(local):
                continue  # tar stores the link itself, without the target bytes.
            size = _upload_size(local)
            total += size
            if collect:
                entries.append((local, os.path.join(relative, name), size))
    return total, entries

# 远端文件的本地缓存根目录：进程级 mkdtemp（0700），退出时整体删除。
# 以前是 gettempdir()/smart_terminal_remote_<alias>：路径可预测、默认权限、
# 永不清理——Linux 上 /tmp 是共享目录，下载的密钥/配置会以 umask 权限长期留盘。
_REMOTE_CACHE_ROOT: Optional[str] = None
_REMOTE_CACHE_LOCK = threading.Lock()
_REMOTE_COPY_MIME = "application/x-stellar-remote-copy"


def _remote_cache_root() -> str:
    global _REMOTE_CACHE_ROOT
    with _REMOTE_CACHE_LOCK:
        if _REMOTE_CACHE_ROOT is None or not os.path.isdir(_REMOTE_CACHE_ROOT):
            _REMOTE_CACHE_ROOT = tempfile.mkdtemp(prefix="stellar-remote-")
            atexit.register(shutil.rmtree, _REMOTE_CACHE_ROOT, ignore_errors=True)
        return _REMOTE_CACHE_ROOT


class _DownloadStatus(QFrame):
    """Show progress for explicit saves without taking focus from the remote tree."""

    progress = pyqtSignal(object, str, 'qint64', 'qint64')
    completed = pyqtSignal(object, str, str, object, bool)

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.group = None
        self.session = None
        self.pending = self.total = 0
        self.saved = []
        self.errors = []
        self.tasks = {}
        self.failed = []
        self._failed_by_host = {}
        self.cancelled = 0
        self.active = None
        self.rate = _TransferRateTracker()
        self._stage_key = None
        self._stage_args = {}
        self._progress_bytes = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(2)
        row = QHBoxLayout()
        self.label = ElidedLabel()
        row.addWidget(self.label, 1)
        self.cancel = QPushButton()
        self.cancel.clicked.connect(self._choose_cancel)
        row.addWidget(self.cancel)
        self.retry = QPushButton()
        self.retry.clicked.connect(self._retry_failed)
        row.addWidget(self.retry)
        self.folder = QPushButton()
        self.folder.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_DirOpenIcon))
        self.folder.setFixedWidth(28)
        self.folder.clicked.connect(self._open_folder)
        row.addWidget(self.folder)
        self.dismiss = QPushButton("×")
        self.dismiss.setFixedWidth(24)
        self.dismiss.clicked.connect(self.hide)
        row.addWidget(self.dismiss)
        layout.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setFixedHeight(5)
        self.bar.setTextVisible(False)
        layout.addWidget(self.bar)
        self.apply_language()
        self.progress.connect(self._progress, Qt.ConnectionType.QueuedConnection)
        self.completed.connect(self._completed, Qt.ConnectionType.QueuedConnection)
        self.hide()

    def apply_language(self):
        self.cancel.setText(t('transfer.cancel'))
        self.retry.setText(t('transfer.retry_failed'))
        self.folder.setAccessibleName(t("remote.open_containing_folder"))
        self.folder.setToolTip(t("remote.open_containing_folder"))
        self.dismiss.setAccessibleName(t("transfer.close"))
        self.dismiss.setToolTip(t("transfer.close"))
        self._render_stage()

    def reset(self, *, remember_failures=False):
        host = _remote_host_key(self.session)
        if remember_failures and host is not None:
            failed, errors = list(self.failed), list(self.errors)
            for token, (request, future) in self.tasks.items():
                if token.cancelled():
                    continue
                # A pending request can be retried once it is removed from the
                # old worker. An in-flight request might already have saved.
                if future is None or future.cancel():
                    reason = t('remote.disconnected_title')
                elif future.done() and not future.cancelled():
                    error = future.exception()
                    if error is None or isinstance(error, (CancelledError, TransferCancelledError)):
                        continue
                    reason = str(error) or type(error).__name__
                else:
                    token.cancel()
                    continue
                failed.append(request)
                errors.append(f'{request[0].path}: {reason}')
            if failed:
                self._failed_by_host[host] = (failed, errors)
        self.group = self.session = None
        self.pending = self.total = 0
        self.saved.clear()
        self.errors.clear()
        self.tasks.clear()
        self.failed.clear()
        self.cancelled = 0
        self.active = None
        self._stage_key = None
        self._progress_bytes = None
        self.hide()

    def restore_failures(self, session):
        self.reset(remember_failures=True)
        previous = self._failed_by_host.pop(_remote_host_key(session), None)
        if previous is None:
            return
        self.session = session
        self.failed, self.errors = previous
        self._set_stage('remote.download_result', saved=0, failed=len(self.failed))
        self.label.setToolTip('\n'.join(self.errors))
        self.cancel.hide()
        self.folder.hide()
        self.bar.hide()
        self.retry.show()
        self.dismiss.show()
        self.show()

    def enqueue(self, session, entries):
        fresh = not self.pending or self.session is not session
        if fresh:
            self.reset()
            self.group = object()
            self.session = session
            self.rate.reset()
        self.total += len(entries)
        self.pending += len(entries)
        if fresh:
            self._set_stage("remote.download_waiting", name=entries[0].name)
            self.bar.setRange(0, 0)
        else:
            self._render_stage()
        self.folder.hide()
        self.dismiss.hide()
        self.retry.hide()
        self.cancel.setEnabled(True)
        self.cancel.show()
        self.bar.show()
        self.show()
        return self.group

    def _choose_cancel(self):
        tasks = [(token, task) for token, task in self.tasks.items() if not token.cancelled()]
        if len(tasks) == 1:
            self._cancel_task(tasks[0][0])
        elif tasks:
            menu = QMenu(self)
            for token, (request, _future) in tasks:
                source, folder, save_path, _version = request
                destination = save_path or os.path.join(folder, source.name)
                action = menu.addAction(f'{source.path} → {destination}'.replace('&', '&&'))
                action.triggered.connect(lambda _checked=False, task=token: self._cancel_task(task))
            menu.exec(self.cancel.mapToGlobal(self.cancel.rect().bottomLeft()))
            menu.deleteLater()

    def _cancel_task(self, token):
        task = self.tasks.get(token)
        if task is None:
            return
        token.cancel()
        if task[1] is not None:
            task[1].cancel()
        self.cancel.setEnabled(any(not task.cancelled() for task in self.tasks))

    def _retry_failed(self):
        if not self.pending and self.failed and self.session is self.panel._session:
            self.panel._enqueue_remote_downloads(self.session, list(self.failed))

    def _set_stage(self, key, *, progress_bytes=None, **args):
        self._stage_key, self._stage_args = key, args
        self._progress_bytes = progress_bytes
        self._render_stage()

    def _render_stage(self):
        if self._stage_key is None:
            return
        text = t(self._stage_key, **self._stage_args)
        if self._progress_bytes is not None:
            stats = self.panel._transfer_stats_text(self.rate, *self._progress_bytes)
            if stats:
                text += f" · {stats}"
        position = f"{self.total - self.pending + 1}/{self.total} · " if self.pending and self.total > 1 else ""
        if not self.pending and self.cancelled and (self.saved or self.errors):
            text += ' · ' + t('transfer.cancelled_count', count=self.cancelled)
        self.label.setText(position + text)

    def _progress(self, group, path, done, total):
        task = None
        if isinstance(group, tuple):
            group, task = group
        if group is not self.group or self.session is not self.panel._session:
            return
        if task is not None and task not in self.tasks:
            return
        self.active = task
        self.panel._touch_activity()
        name = posixpath.basename(path)
        if done < 0 or total < 0:
            self._set_stage("remote.downloading_unknown", name=name)
            self.bar.setRange(0, 0)
        elif done >= total:
            self._set_stage("remote.download_verifying", name=name)
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(1000 * done / total))
            self.rate.update(path, done)
            self._set_stage("remote.downloading", progress_bytes=(done, total), name=name,
                            done=self.panel._fmt_size(done), total=self.panel._fmt_size(total))

    def _completed(self, group, saved_path, error, token=None, cancelled=False):
        if group is not self.group or self.session is not self.panel._session:
            return
        task = self.tasks.pop(token, None)
        if cancelled:
            self.cancelled += 1
        elif error:
            self.errors.append(error)
            if task is not None:
                self.failed.append(task[0])
        else:
            self.saved.append(saved_path)
        self.panel._touch_activity()
        self.pending -= 1
        if self.active is None or self.active is token:
            self.active = None
            self.rate.reset()
        if self.pending:
            if self.active is None:
                self.bar.setRange(0, 0)
                self._set_stage("transfer.state_pending")
            else:
                self._render_stage()
            return
        self.bar.hide()
        self.cancel.hide()
        self.retry.setVisible(bool(self.failed))
        self.dismiss.show()
        self.folder.setVisible(bool(self.saved))
        if self.errors:
            self._set_stage("remote.download_result", saved=len(self.saved), failed=len(self.errors))
        elif not self.saved and self.cancelled:
            self._set_stage('transfer.state_skipped')
        elif len(self.saved) == 1:
            self._set_stage("remote.download_saved", name=os.path.basename(self.saved[0]))
        else:
            self._set_stage("remote.download_saved_count", count=len(self.saved))
        lines = self.saved + self.errors
        if self.cancelled:
            lines = [*lines, t('transfer.cancelled_count', count=self.cancelled)]
        self.label.setToolTip("\n".join(lines))
        if self.errors:
            self.panel._toast_error("\n".join(self.errors))

    def _open_folder(self):
        folders = list(dict.fromkeys(os.path.dirname(path) for path in self.saved))
        if not folders:
            return
        folder = folders[0]
        if len(folders) > 1:
            menu = QMenu(self)
            for path in folders:
                menu.addAction(path.replace("&", "&&")).setData(path)
            action = menu.exec(self.folder.mapToGlobal(self.folder.rect().bottomLeft()))
            folder = action.data() if action else None
            menu.deleteLater()
        if folder and not QDesktopServices.openUrl(QUrl.fromLocalFile(folder)):
            self.panel._toast_error(t("explorer.open_default_failed", name=folder))


class _ClipboardSnapshot:
    """Own a download until Finder receives its URLs or the request is discarded."""

    def __init__(self, directory, paths):
        self.paths = paths
        # A queued Qt signal can disappear along with its receiving window.
        # Reclaim unused trees off the GUI thread even if the slot never runs.
        self.discard = weakref.finalize(self, self._queue_cleanup, directory)
        self.discard.atexit = False  # the private cache root already has exit cleanup

    @staticmethod
    def _queue_cleanup(directory):
        if not QApplication.closingDown():
            QThreadPool.globalInstance().start(partial(shutil.rmtree, directory, ignore_errors=True))

    def publish(self, text):
        explorer_clipboard.mirror_file_urls(self.paths, text)
        self.discard.detach()  # Finder may still be reading after another copy


def _remote_cache_dir(host_alias: str, *parts: str) -> str:
    """<根>/<alias>/<parts…>，目录不存在则建（继承根目录的私有权限）。"""
    safe_alias = "".join(c if c.isalnum() or c in '-._' else '_' for c in host_alias)
    d = os.path.join(_remote_cache_root(), safe_alias, *parts)
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _editor_cache_path(host_alias: str, remote_path: str, name: str) -> str:
    local_dir = _remote_cache_dir(host_alias, *remote_path.strip("/").split("/")[:-1])
    return explorer_common.local_download_path(local_dir, name)


# 子项的 UserRole 数据键
_ROLE_ENTRY = Qt.ItemDataRole.UserRole
_ROLE_LOADED = Qt.ItemDataRole.UserRole + 1
# 目录展开请求的递增 generation：响应回来时 gen 失配 → 该节点其间被
# 刷新/重新请求过，旧结果直接丢弃（防竞态串台）
_ROLE_REQ_GEN = Qt.ItemDataRole.UserRole + 2
_ROLE_HOST_BASE_LABEL = Qt.ItemDataRole.UserRole + 3
_ROLE_FORWARD_BADGE = Qt.ItemDataRole.UserRole + 4

# 传输进度条按字节推进时的刻度（千分比）：总字节已知时用它做 QProgressDialog
# 的最大值，条子才会随字节平滑推进；否则刻度只能是「完成的任务数」，
# 单任务传输（整目录 tar 流 / 单个大文件）会全程停在 0 直到结束才跳满。
def _stream_position(prefix: list, sizes: list, cur_bytes: int) -> tuple:
    """按「整批已传字节」反推当前正在传第几个文件、这个文件传了多少。

    批量上传（tar 单流，或单 worker 上串行的逐文件）严格按给定顺序推进，
    所以累计字节能定位到具体的文件——否则列表里 64 行只能都显示整批的
    同一个数字。tar 的头部/补齐（每个文件 ≤1KB）会让位置略微超前，
    对显示无影响。

    prefix[i] 是第 i 个文件的起始累计字节。返回 (下标, 该文件已传字节)。
    """
    if not sizes:
        return (0, 0)
    idx = bisect.bisect_right(prefix, max(0, cur_bytes)) - 1
    idx = max(0, min(idx, len(sizes) - 1))
    done = min(sizes[idx] or 0, max(0, cur_bytes - prefix[idx]))
    return (idx, done)


class _AddHostDialog(QDialog):
    """SSH 主机文本输入对话框 —— 暗色主题，替代原生 QInputDialog。

    复用项目里其它对话框的配色（#1e1e2e 背景 / #667eea 强调色 / #3d3d5c 边框）。
    默认用于「添加主机」；传入 title/hint/placeholder/initial/ok_label 可复用为
    「重命名」等场景。返回值通过 `value()` 取。
    """

    def __init__(self, parent=None, *, title=None, hint=None,
                 placeholder="deploy@10.0.0.5:22", initial="", ok_label=None,
                 with_alias=False, initial_alias=""):
        super().__init__(parent)
        self._with_alias = with_alias
        title = title or t("remote.add_host_title")
        hint = hint if hint is not None else t("remote.add_host_hint")
        ok_label = ok_label or t("remote.add_host_ok")
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(360)
        self.setStyleSheet("""
            QDialog {
                background-color: #1e1e2e;
            }
            QLabel#title {
                color: #eaeaea;
                font-size: 15px;
                font-weight: 600;
            }
            QLabel#hint {
                color: #8a8aa0;
                font-size: 12px;
            }
            QLineEdit {
                background-color: #2d2d44;
                color: #eaeaea;
                border: 1px solid #3d3d5c;
                border-radius: 6px;
                padding: 8px 10px;
                font-size: 13px;
                selection-background-color: #667eea;
            }
            QLineEdit:focus {
                border: 1px solid #667eea;
            }
            QPushButton {
                background-color: #2d2d44;
                color: #eaeaea;
                border: 1px solid #3d3d5c;
                border-radius: 6px;
                padding: 7px 18px;
                font-size: 13px;
            }
            QPushButton:hover {
                border: 1px solid #6a5d8a;
            }
            QPushButton#ok {
                background-color: #667eea;
                border: 1px solid #667eea;
                color: white;
                font-weight: 600;
            }
            QPushButton#ok:hover {
                background-color: #764ba2;
                border: 1px solid #764ba2;
            }
            QPushButton#ok:disabled {
                background-color: #3a3a52;
                border: 1px solid #3a3a52;
                color: #777;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        title_lbl = QLabel(title)
        title_lbl.setObjectName("title")
        layout.addWidget(title_lbl)

        if hint:
            hint_lbl = QLabel(hint)
            hint_lbl.setObjectName("hint")
            hint_lbl.setWordWrap(True)
            layout.addWidget(hint_lbl)

        self._edit = QLineEdit()
        self._edit.setPlaceholderText(placeholder)
        self._edit.setClearButtonEnabled(True)
        if initial:
            self._edit.setText(initial)
            self._edit.selectAll()
        layout.addWidget(self._edit)

        # 可选别名输入（仅「添加主机」用）：留空则后端按主机名生成
        self._alias_edit = None
        if with_alias:
            alias_lbl = QLabel(t("remote.add_host_alias_label"))
            alias_lbl.setObjectName("hint")
            layout.addWidget(alias_lbl)
            self._alias_edit = QLineEdit()
            self._alias_edit.setPlaceholderText(
                t("remote.add_host_alias_placeholder"))
            self._alias_edit.setClearButtonEnabled(True)
            if initial_alias:
                self._alias_edit.setText(initial_alias)
            self._alias_edit.returnPressed.connect(
                lambda: self.accept() if self._edit.text().strip() else None)
            layout.addWidget(self._alias_edit)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        cancel_btn = QPushButton(t("remote.add_host_cancel"))
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self._ok_btn = QPushButton(ok_label)
        self._ok_btn.setObjectName("ok")
        self._ok_btn.setDefault(True)
        self._ok_btn.setEnabled(bool(initial.strip()))
        self._ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(self._ok_btn)

        layout.addLayout(btn_row)

        # 输入为空时禁用 OK，回车直接提交
        self._edit.textChanged.connect(
            lambda s: self._ok_btn.setEnabled(bool(s.strip()))
        )
        self._edit.returnPressed.connect(
            lambda: self.accept() if self._edit.text().strip() else None
        )
        self._edit.setFocus()

    def value(self) -> str:
        return self._edit.text().strip()

    def alias(self) -> str:
        return self._alias_edit.text().strip() if self._alias_edit else ""


class _MfaLoginDialog(QDialog):
    """MFA / 动态码登录对话框（配色沿用 _AddHostDialog）。

    两种用法：
    - 完整模式（reauth=False）：连接前先把动态码（以及可选的登录密码）收齐，
      连上后这条 SFTP 主连接一直复用 —— 列目录、上传下载都不再要码。还能选
      主连接的空闲保持时长，以及要不要顺带开一个 SSH 终端标签（终端是另一条
      连接，会再要一次码，默认不开）。
    - 追问模式（reauth=True）：连接过程中服务器又问了一步（换了新码 / 主连接
      断了要重认证），把服务器的原始提示照原样显示，只收这一个答案。

    取值：code() / password() / keep_secs() / open_terminal()。
    """

    # (秒, i18n key)；0 = 不自动断开
    KEEP_CHOICES = (
        (3600, "remote.mfa_keep_1h"),
        (4 * 3600, "remote.mfa_keep_4h"),
        (8 * 3600, "remote.mfa_keep_8h"),
        (24 * 3600, "remote.mfa_keep_24h"),
        (0, "remote.mfa_keep_never"),
    )
    DEFAULT_KEEP_SECS = 8 * 3600

    def __init__(self, parent=None, *, alias: str, reauth: bool = False,
                 prompt: Optional[str] = None, echo: bool = True,
                 keep_secs: Optional[int] = None,
                 terminal_default: bool = False):
        super().__init__(parent)
        self._reauth = reauth
        self._keep_combo = None
        self._password_edit = None
        self._terminal_check = None
        title = (t("remote.mfa_reauth_title", host=alias) if reauth
                 else t("remote.mfa_title", host=alias))
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(420)
        self.setStyleSheet("""
            QDialog { background-color: #1e1e2e; }
            QLabel#title { color: #eaeaea; font-size: 15px; font-weight: 600; }
            QLabel#hint { color: #8a8aa0; font-size: 12px; }
            QLabel#field { color: #b8b8cc; font-size: 12px; }
            QLineEdit {
                background-color: #2d2d44; color: #eaeaea;
                border: 1px solid #3d3d5c; border-radius: 6px;
                padding: 8px 10px; font-size: 13px;
                selection-background-color: #667eea;
            }
            QLineEdit:focus { border: 1px solid #667eea; }
            QComboBox {
                background-color: #2d2d44; color: #eaeaea;
                border: 1px solid #3d3d5c; border-radius: 6px;
                padding: 6px 10px; font-size: 13px;
            }
            QComboBox QAbstractItemView {
                background-color: #2d2d44; color: #eaeaea;
                selection-background-color: #667eea;
                border: 1px solid #3d3d5c;
            }
            QCheckBox { color: #b8b8cc; font-size: 12px; spacing: 6px; }
            QPushButton {
                background-color: #2d2d44; color: #eaeaea;
                border: 1px solid #3d3d5c; border-radius: 6px;
                padding: 7px 18px; font-size: 13px;
            }
            QPushButton:hover { border: 1px solid #6a5d8a; }
            QPushButton#ok {
                background-color: #667eea; border: 1px solid #667eea;
                color: white; font-weight: 600;
            }
            QPushButton#ok:hover {
                background-color: #764ba2; border: 1px solid #764ba2;
            }
            QPushButton#ok:disabled {
                background-color: #3a3a52; border: 1px solid #3a3a52; color: #777;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)

        title_lbl = QLabel(title)
        title_lbl.setObjectName("title")
        layout.addWidget(title_lbl)

        hint_lbl = QLabel(t("remote.mfa_reauth_hint") if reauth
                          else t("remote.mfa_hint"))
        hint_lbl.setObjectName("hint")
        hint_lbl.setWordWrap(True)
        layout.addWidget(hint_lbl)

        code_lbl = QLabel(prompt if (reauth and prompt) else t("remote.mfa_code_label"))
        code_lbl.setObjectName("field")
        code_lbl.setWordWrap(True)
        layout.addWidget(code_lbl)

        self._code_edit = QLineEdit()
        self._code_edit.setPlaceholderText(t("remote.mfa_code_placeholder"))
        # 追问模式按服务器的 echo 标志决定明/暗文；完整模式的动态码明文可见，
        # 方便用户核对自己有没有抄错位
        if reauth and not echo:
            self._code_edit.setEchoMode(QLineEdit.EchoMode.Password)
        layout.addWidget(self._code_edit)

        if not reauth:
            pw_lbl = QLabel(t("remote.mfa_password_label"))
            pw_lbl.setObjectName("field")
            pw_lbl.setWordWrap(True)
            layout.addWidget(pw_lbl)
            self._password_edit = QLineEdit()
            self._password_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self._password_edit.setPlaceholderText(
                t("remote.mfa_password_placeholder"))
            layout.addWidget(self._password_edit)

            keep_lbl = QLabel(t("remote.mfa_keep_label"))
            keep_lbl.setObjectName("field")
            layout.addWidget(keep_lbl)
            self._keep_combo = QComboBox()
            suppress_popup_flash(self._keep_combo)
            want = self.DEFAULT_KEEP_SECS if keep_secs is None else keep_secs
            for i, (secs, key) in enumerate(self.KEEP_CHOICES):
                self._keep_combo.addItem(t(key), secs)
                if secs == want:
                    self._keep_combo.setCurrentIndex(i)
            layout.addWidget(self._keep_combo)

            self._terminal_check = QCheckBox(t("remote.mfa_open_terminal"))
            # 能复用主连接时终端不用再输码 → 默认勾上；否则保守地不开
            self._terminal_check.setChecked(bool(terminal_default))
            layout.addWidget(self._terminal_check)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        cancel_btn = QPushButton(t("remote.add_host_cancel"))
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        self._ok_btn = QPushButton(t("remote.mfa_ok"))
        self._ok_btn.setObjectName("ok")
        self._ok_btn.setDefault(True)
        self._ok_btn.setEnabled(False)
        self._ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(self._ok_btn)
        layout.addLayout(btn_row)

        self._code_edit.textChanged.connect(self._sync_ok_state)
        self._code_edit.returnPressed.connect(self._submit_if_ready)
        if self._password_edit is not None:
            self._password_edit.textChanged.connect(self._sync_ok_state)
            self._password_edit.returnPressed.connect(self._submit_if_ready)
        self._code_edit.setFocus()

    def _sync_ok_state(self, *_):
        # 有些堡垒机只问密码不问码，反之亦然 —— 任一格填了就允许提交
        self._ok_btn.setEnabled(bool(self.code() or self.password()))

    def _submit_if_ready(self):
        if self._ok_btn.isEnabled():
            self.accept()

    def code(self) -> str:
        return self._code_edit.text().strip()

    def password(self) -> str:
        return self._password_edit.text() if self._password_edit else ""

    def keep_secs(self) -> int:
        if self._keep_combo is None:
            return self.DEFAULT_KEEP_SECS
        val = self._keep_combo.currentData()
        return int(val) if val is not None else self.DEFAULT_KEEP_SECS

    def open_terminal(self) -> bool:
        return bool(self._terminal_check and self._terminal_check.isChecked())


# 进程内共享的「已生效端口转发」登记：alias -> 规则 key 集合（见
# RemoteExplorerPanel._active_forwards 的说明）
_ACTIVE_FORWARDS: dict[str, set] = {}
_FORWARD_PANELS = weakref.WeakSet()
_INDEPENDENT_AUTO_PENDING = set()
_INDEPENDENT_AUTO_LOCK = threading.Lock()
_FORWARD_DIALOGS = weakref.WeakValueDictionary()
_FORWARD_DIALOGS_OPENING: set[str] = set()


class _ForwardRuleDelegate(QStyledItemDelegate):
    """状态刷新时保持紧凑行高，不依赖样式重新计算后的 item padding。"""

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setHeight(max(option.fontMetrics.height(),
                           self.parent().iconSize().height()) + 4)
        return size


class _ForwardRuleForm(QHBoxLayout):
    """新增和编辑共用相同的端口字段。"""

    def __init__(self, spec=None):
        super().__init__()
        spec = spec or {}
        self.setSpacing(6)
        self.kind = QComboBox()
        suppress_popup_flash(self.kind)
        for kind, key in (("L", "local"), ("R", "remote"), ("D", "socks")):
            self.kind.addItem(t("remote.fwd_type_" + key), kind)
        index = self.kind.findData(str(spec.get("type") or "L").upper())
        self.kind.setCurrentIndex(max(0, index))
        self.addWidget(self.kind)
        self.bind_host = QLineEdit(str(spec.get("bind_host") or "127.0.0.1"))
        self.bind_port = QLineEdit(str(spec.get("bind_port") or ""))
        self.dest_host = QLineEdit(str(spec.get("dest_host") or "127.0.0.1"))
        self.dest_port = QLineEdit(str(spec.get("dest_port") or ""))
        self.arrow = QLabel("→")
        self.arrow.setObjectName("field")
        for widget, width in ((self.bind_host, 110), (self.bind_port, 70),
                              (self.arrow, None), (self.dest_host, 110), (self.dest_port, 70)):
            if width:
                widget.setFixedWidth(width)
            self.addWidget(widget)
        for field in (self.bind_port, self.dest_port):
            field.setPlaceholderText(t("remote.fwd_port"))
        self.kind.currentIndexChanged.connect(self._sync_destination)
        self._sync_destination()

    def _sync_destination(self):
        for field in (self.dest_host, self.dest_port, self.arrow):
            field.setEnabled(self.kind.currentData() != "D")

    def spec(self, previous=None):
        return {**(previous or {}),
                "type": self.kind.currentData(),
                "bind_host": self.bind_host.text().strip() or "127.0.0.1",
                "bind_port": self.bind_port.text().strip(),
                "dest_host": self.dest_host.text().strip() or "127.0.0.1",
                "dest_port": self.dest_port.text().strip(),
                "auto": bool(previous and previous.get("auto"))}


class _ForwardDialogOverlay(QWidget):
    """Keep the forwarding editor and its keyboard focus in the owning window."""

    def __init__(self, owner, dialog):
        super().__init__(owner)
        self._dialog = dialog
        self._previous_focus = owner.focusWidget()
        self.setObjectName('forwardDialogOverlay')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet('QWidget#forwardDialogOverlay { background: transparent; }')
        layout = QVBoxLayout(self)
        self._scroll = QScrollArea(self)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._scroll.setWidgetResizable(True)
        dialog.setModal(False)
        dialog.setParent(self._scroll, Qt.WindowType.Widget)
        self._scroll.setWidget(dialog)
        layout.addWidget(self._scroll, alignment=Qt.AlignmentFlag.AlignCenter)
        owner.installEventFilter(self)
        self._fit()

    def _fit(self):
        self.setGeometry(self.parentWidget().rect())
        desired = self._dialog.sizeHint().expandedTo(self._dialog.minimumSize())
        self._scroll.setFixedSize(desired.boundedTo(self.contentsRect().size() - QSize(22, 22))
                                  .expandedTo(QSize(1, 1)))

    def eventFilter(self, obj, event):
        if obj is self.parentWidget():
            if event.type() == QEvent.Type.Resize:
                self._fit()
            elif event.type() == QEvent.Type.Close and self.isVisible():
                self._dialog.reject()
        return super().eventFilter(obj, event)

    def dismiss(self):
        owner = self.parentWidget()
        owner.removeEventFilter(self)
        self.hide()
        focus = self._previous_focus
        if owner.isActiveWindow() and focus is not None and not sip.isdeleted(focus) and focus.isVisible():
            focus.setFocus()
        self.deleteLater()


class _ForwardsDialog(QDialog):
    """端口转发管理（一台主机多条规则）。

    规则挂在**已有的 ssh 主连接**上（`ssh -O forward`），所以对要动态码的
    堡垒机也能随时加/撤，不用重新认证。规则按主机别名持久化，勾了「自动」
    的下次 MFA 登录连上就自动挂。

    列表项 UserRole 存规则 dict；取值用 rules()。
    """

    def __init__(self, parent=None, *, alias: str, rules: list,
                 apply_cb=None, cancel_cb=None, active: Optional[set] = None,
                 force_cb=None, groups=None, selected_group="", save_cb=None,
                 status_cb=None, status_runner=None, probe_cb=None,
                 active_changed=None, independent=False, discover_cb=None, initial_status=None):
        super().__init__(parent)
        self._alias = alias
        self._apply_cb = apply_cb          # (spec) -> None，抛异常表示失败
        self._cancel_cb = cancel_cb
        self._force_cb = force_cb          # (spec) -> None：端口被 ssh 占着时强制释放再挂
        self._probe_cb = probe_cb
        self._independent = independent
        rules = rules or []
        legacy_keys = {}
        for rule in rules:
            legacy_keys.setdefault(self._legacy_rule_key(rule), self.rule_key(rule))
        self._active = {legacy_keys.get(key, key) for key in active or ()}
        self._active_changed = active_changed
        self._status_cb = status_cb
        self._status_runner = status_runner or (lambda fn: fn())
        self._status_executor = None
        self._status_pending = None
        self._status_revision = 0
        self._status_closed = False
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(1000 if independent else 15000)
        self._status_timer.timeout.connect(self._start_status_refresh)
        self._status_poll_timer = QTimer(self)
        self._status_poll_timer.setInterval(100)
        self._status_poll_timer.timeout.connect(self._poll_status_refresh)
        self.finished.connect(self._stop_status_refresh)
        self._states = {}
        self._operation_running = False
        self._uncertain = set()
        self._errors = {}
        groups = groups if isinstance(groups, dict) else {}
        self._groups = {name: list(dict.fromkeys(legacy_keys.get(key, key) for key in keys))
                        for name, keys in groups.items()
                        if isinstance(name, str) and name.strip() and isinstance(keys, list)
                        and all(isinstance(key, str) for key in keys)}
        self._save_cb = save_cb
        self._batch_running = False
        self.setWindowTitle(t("remote.fwd_title", host=alias))
        self.setModal(True)
        self.setMinimumWidth(720)
        self.setStyleSheet("""
            QDialog { background-color: #1e1e2e; }
            QLabel { color: #eaeaea; }
            QLabel#title { color: #eaeaea; font-size: 15px; font-weight: 600; }
            QLabel#hint { color: #8a8aa0; font-size: 12px; }
            QLabel#field { color: #b8b8cc; font-size: 12px; }
            QCheckBox { color: #b8b8cc; }
            QListWidget {
                background-color: #2d2d44; color: #eaeaea;
                border: 1px solid #3d3d5c; border-radius: 6px; padding: 2px;
            }
            QListWidget::item { padding: 2px 6px; border-radius: 4px; }
            QListWidget::item:selected { background-color: #667eea; }
            QLineEdit, QComboBox {
                background-color: #2d2d44; color: #eaeaea;
                border: 1px solid #3d3d5c; border-radius: 6px;
                padding: 6px 8px; font-size: 13px;
            }
            QLineEdit:focus { border: 1px solid #667eea; }
            QComboBox QAbstractItemView {
                background-color: #2d2d44; color: #eaeaea;
                selection-background-color: #667eea; border: 1px solid #3d3d5c;
            }
            QPushButton {
                background-color: #2d2d44; color: #eaeaea;
                border: 1px solid #3d3d5c; border-radius: 6px;
                padding: 6px 14px; font-size: 13px;
            }
            QPushButton:hover { border: 1px solid #6a5d8a; }
            QPushButton#ok {
                background-color: #667eea; border: 1px solid #667eea;
                color: white; font-weight: 600;
            }
            QPushButton#ok:hover { background-color: #764ba2; border: 1px solid #764ba2; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)

        title = QLabel(t("remote.fwd_title", host=alias))
        title.setObjectName("title")
        layout.addWidget(title)
        hint = QLabel(t("remote.fwd_independent_hint" if independent else "remote.fwd_hint"))
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        group_row = QHBoxLayout()
        group_label = QLabel(t("remote.fwd_group"))
        group_label.setObjectName("field")
        group_row.addWidget(group_label)
        self._group_combo = QComboBox()
        suppress_popup_flash(self._group_combo)
        group_row.addWidget(self._group_combo, 1)
        save_as = QPushButton(t("remote.fwd_group_save_as"))
        save_as.clicked.connect(self._save_group_as)
        group_row.addWidget(save_as)
        self._group_update = QPushButton(t("remote.fwd_group_update"))
        self._group_update.clicked.connect(self._update_group)
        group_row.addWidget(self._group_update)
        self._group_delete = QPushButton(t("remote.fwd_group_delete"))
        self._group_delete.clicked.connect(self._delete_group)
        group_row.addWidget(self._group_delete)
        layout.addLayout(group_row)

        self._list = QListWidget()
        self._list.setMinimumHeight(190)
        self._list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self._list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._list.setDropIndicatorShown(True)
        self._list.setDragDropOverwriteMode(False)
        self._list.setToolTip(t("remote.fwd_reorder_hint"))
        self._list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list.customContextMenuRequested.connect(self._show_rule_menu)
        self._list.setIconSize(QSize(10, 10))
        # uniformItemSizes 只保证行之间等高；缓存失效后整表仍可能一起变高。
        # delegate 明确行高，避免 Start/Stop 触发样式重算时行间距跳动。
        self._list.setItemDelegate(_ForwardRuleDelegate(self._list))
        self._list.setUniformItemSizes(True)
        layout.addWidget(self._list, 1)
        for r in rules:
            self._add_item(dict(r))

        self._group_status = QLabel()
        self._group_status.setObjectName("hint")
        self._group_status.setWordWrap(True)
        layout.addWidget(self._group_status)
        batch_row = QHBoxLayout()
        for label, slot in (("remote.fwd_check_all", lambda: self._check_all(True)),
                            ("remote.fwd_check_none", lambda: self._check_all(False)),
                            ("remote.fwd_group_start", lambda: self._apply_checked(False)),
                            ("remote.fwd_group_stop", lambda: self._apply_checked(True))):
            button = QPushButton(t(label))
            button.clicked.connect(slot)
            batch_row.addWidget(button)
        layout.addLayout(batch_row)
        self._list.itemChanged.connect(self._sync_group_status)
        self._list.model().rowsMoved.connect(self._on_rules_reordered)
        self._group_combo.currentIndexChanged.connect(self._select_group)
        self._reload_groups(selected_group)

        # —— 新增一条 ——
        self._add_form = form = _ForwardRuleForm()
        add_btn = QPushButton(t("remote.fwd_add"))
        add_btn.clicked.connect(self._on_add)
        form.addWidget(add_btn)
        layout.addLayout(form)

        # —— 操作 ——
        row = QHBoxLayout()
        row.setSpacing(8)
        self._auto_check = QCheckBox(t("remote.fwd_auto"))
        self._auto_check.stateChanged.connect(self._on_auto_toggled)
        row.addWidget(self._auto_check)
        row.addStretch(1)
        if discover_cb is not None:
            discover_btn = QPushButton(t('remote.fwd_discover'))
            discover_btn.clicked.connect(lambda: self._discover_ports(discover_cb))
            row.addWidget(discover_btn)
        # Set the parent before setVisible() so Qt cannot show a separate window.
        refresh_btn = QPushButton(t("remote.fwd_refresh"), self)
        refresh_btn.clicked.connect(self._refresh_statuses)
        refresh_btn.setVisible(status_cb is not None)
        row.addWidget(refresh_btn)
        self._probe_btn = QPushButton(t('remote.fwd_probe'), self)
        self._probe_btn.setVisible(probe_cb is not None)
        self._probe_btn.clicked.connect(self._probe_selected)
        row.addWidget(self._probe_btn)
        layout.addLayout(row)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch(1)
        start_btn = self._start_btn = QPushButton(t("remote.fwd_start"))
        start_btn.clicked.connect(lambda: self._apply_selected(False))
        row.addWidget(start_btn)
        stop_btn = self._stop_btn = QPushButton(t("remote.fwd_stop"))
        stop_btn.clicked.connect(lambda: self._apply_selected(True))
        row.addWidget(stop_btn)
        self._restart_btn = QPushButton(t("remote.fwd_restart"))
        self._restart_btn.clicked.connect(self._restart_selected)
        row.addWidget(self._restart_btn)
        del_btn = self._delete_btn = QPushButton(t("remote.fwd_delete"))
        del_btn.clicked.connect(self._on_delete)
        row.addWidget(del_btn)
        close_btn = QPushButton(t("remote.fwd_close"))
        self._close_btn = close_btn
        close_btn.setObjectName("ok")
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        row.addWidget(close_btn)
        layout.addLayout(row)

        self._list.currentItemChanged.connect(self._sync_auto_check)
        if self._list.count():
            self._list.setCurrentRow(0)
        if initial_status is not None:
            states, error = initial_status
            if error is None:
                try:
                    self._apply_statuses(states)
                except Exception as exc:
                    self._apply_status_error(exc)
            else:
                self._apply_status_error(error)
        elif self._status_cb is not None:
            self._refresh_statuses()
        self._sync_action_buttons()

    # ---- 规则 <-> 列表项 ----

    @staticmethod
    def rule_key(spec: dict) -> str:
        """完整 SSH 规则身份，监听相同而目标不同的规则仍各自独立。"""
        try:
            return '|'.join(ssh_control.forward_args(spec))
        except ValueError:
            return (f'invalid|{_ForwardsDialog._legacy_rule_key(spec)}|'
                    f'{spec.get("dest_host")!r}|{spec.get("dest_port")!r}')

    @staticmethod
    def _legacy_rule_key(spec: dict) -> str:
        """兼容旧版按监听端保存的分组。"""
        return (f'{str(spec.get("type") or "L").upper()}|'
                f'{spec.get("bind_host") or "127.0.0.1"}|{spec.get("bind_port")}')

    @staticmethod
    def _listener_key(spec):
        try:
            kind, endpoints = ssh_control.forward_args(spec)
        except ValueError:
            return None
        host, port, *_ = endpoints.split(':')
        return kind == '-R', host.lower(), port

    def _has_active_alternative(self, spec):
        key = self.rule_key(spec)
        listener = self._listener_key(spec)
        if not listener:
            return False
        for other in self.rules():
            other_key = self.rule_key(other)
            if other_key != key and other_key in self._active and self._listener_key(other) == listener:
                return True
        return False

    def _add_item(self, spec: dict) -> QListWidgetItem:
        item = QListWidgetItem()
        item.setData(_ROLE_ENTRY, spec)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Unchecked)
        self._list.addItem(item)
        error = ssh_control.forward_rule_error(spec)
        if error:
            key = self.rule_key(spec)
            self._states[key] = 'invalid'
            self._errors[key] = error
            self._active.discard(key)
        self._refresh_item(item)
        return item

    def _item_text(self, spec: dict) -> str:
        auto = " · " + t("remote.fwd_auto_short") if spec.get("auto") else ""
        return f"{ssh_control.forward_label(spec)}{auto}"

    _status_icons: dict = {}

    @classmethod
    def _status_icon(cls, active: bool) -> QIcon:
        # 状态点用自绘图标而非 ●/○ 字符：两个字符会回退到行高不同的字体，
        # 启用后那一行会变高，列表行距参差不齐
        icon = cls._status_icons.get(active)
        if icon is None:
            icon = QIcon()
            for scale in (1, 2):
                pm = QPixmap(10 * scale, 10 * scale)
                pm.setDevicePixelRatio(scale)
                pm.fill(Qt.GlobalColor.transparent)
                p = QPainter(pm)
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                if active:
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QColor("#4ade80"))
                    p.drawEllipse(1, 1, 8, 8)
                else:
                    p.setPen(QPen(QColor("#b8b8cc"), 1.2))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawEllipse(QRectF(1.5, 1.5, 7.0, 7.0))
                p.end()
                icon.addPixmap(pm)
            cls._status_icons[active] = icon
        return icon

    def _is_item_active(self, item: QListWidgetItem) -> bool:
        return self.rule_key(item.data(_ROLE_ENTRY) or {}) in self._active

    def _refresh_item(self, item: QListWidgetItem):
        key = self.rule_key(item.data(_ROLE_ENTRY))
        state = self._states.get(key, 'running' if key in self._active else 'stopped')
        item.setText(self._item_text(item.data(_ROLE_ENTRY)) + ' · '
                     + t('remote.fwd_state_' + state))
        item.setIcon(self._status_icon(self._is_item_active(item)))
        item.setToolTip(self._errors.get(key, '') or (
            t('remote.fwd_unknown_hint') if state == 'unknown' else ''))

    def _refresh_statuses(self):
        if (self._batch_running or self._operation_running or self._status_cb is None
                or self._status_pending is not None):
            return
        self._status_revision += 1
        self._operation_running = True
        self.setEnabled(False)
        try:
            specs = self.rules()
            states = self._status_runner(lambda: self._status_cb(specs))
            self._apply_statuses(states)
        except Exception as exc:
            self._apply_status_error(exc)
            QMessageBox.warning(self, t('remote.fwd_title', host=self._alias), str(exc))
        finally:
            self._operation_running = False
            self.setEnabled(True)
            self._sync_action_buttons()

    def _apply_statuses(self, states):
        if (len(states) != self._list.count() or any(
                state not in ('running', 'stopped', 'starting', 'stopping', 'unknown', 'invalid')
                for state in states)):
            raise RuntimeError(t('remote.fwd_status_invalid'))
        before = self._active.copy()
        running_listeners = {self._listener_key(spec) for spec, state in zip(self.rules(), states)
                             if state == 'running'}
        for i, state in enumerate(states):
            item = self._list.item(i)
            spec = item.data(_ROLE_ENTRY)
            key = self.rule_key(spec)
            error = ssh_control.forward_rule_error(spec)
            if error:
                state = 'invalid'
            elif state == 'unknown' and self._listener_key(spec) in running_listeners:
                state = 'stopped'
            self._states[key] = state
            self._errors.pop(key, None)
            if error:
                self._errors[key] = error
            self._uncertain.add(key) if state == 'unknown' else self._uncertain.discard(key)
            self._active.add(key) if state == 'running' else self._active.discard(key)
            self._refresh_item(item)
        self._sync_action_buttons()
        self._publish_active_delta(before)

    def _publish_active_delta(self, before):
        if self._active_changed is not None and before != self._active:
            self._active_changed(self._active - before, before - self._active)

    def _apply_status_error(self, error):
        self._apply_statuses(['unknown'] * self._list.count())
        for i in range(self._list.count()):
            item = self._list.item(i)
            key = self.rule_key(item.data(_ROLE_ENTRY))
            if self._states.get(key) != 'invalid':
                self._errors[key] = str(error)
                self._refresh_item(item)

    def showEvent(self, event):
        super().showEvent(event)
        self._status_closed = False
        if self._status_cb is not None:
            self._status_timer.start()
            if self._status_pending is not None:
                self._status_poll_timer.start()

    def hideEvent(self, event):
        self._status_revision += 1
        self._status_timer.stop()
        self._status_poll_timer.stop()
        super().hideEvent(event)

    def _start_status_refresh(self):
        if (self._status_closed or not self.isVisible() or self._status_cb is None
                or self._operation_running or self._batch_running or self._status_pending is not None):
            return
        if self._status_executor is None:
            self._status_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='forward-status')
            # Parent destruction can bypass QDialog.finished. This cleanup uses
            # only the executor, never an already-destroyed Qt object.
            executor = self._status_executor
            self.destroyed.connect(lambda _=None, pool=executor:
                                   pool.shutdown(wait=False, cancel_futures=True))
        specs = copy.deepcopy(self.rules())
        future = self._status_executor.submit(self._status_cb, specs)
        self._status_pending = (future, specs, self._status_revision)
        self._status_poll_timer.start()

    def _poll_status_refresh(self):
        if self._status_pending is None:
            self._status_poll_timer.stop()
            return
        future, specs, revision = self._status_pending
        if not future.done():
            return
        self._status_pending = None
        self._status_poll_timer.stop()
        if (self._status_closed or not self.isVisible() or self._operation_running
                or self._batch_running or revision != self._status_revision or specs != self.rules()):
            return
        try:
            self._apply_statuses(future.result())
        except Exception as exc:
            # Background failures are visible as unknown state, not repeated
            # modal popups. Explicit manual refresh still provides an error.
            self._apply_status_error(exc)

    def _stop_status_refresh(self, *_args):
        self._status_closed = True
        self._status_revision += 1
        self._status_timer.stop()
        self._status_poll_timer.stop()
        if self._status_pending is not None:
            self._status_pending[0].cancel()
            self._status_pending = None
        if self._status_executor is not None:
            self._status_executor.shutdown(wait=False, cancel_futures=True)
            self._status_executor = None

    def _sync_action_buttons(self):
        item = self._list.currentItem()
        key = self.rule_key(item.data(_ROLE_ENTRY)) if item else None
        can_change = (item is not None and not self._operation_running and not self._batch_running
                      and self._states.get(key) not in ('starting', 'stopping'))
        enabled = can_change and self._states.get(key) != 'invalid'
        self._start_btn.setEnabled(enabled and key not in self._active)
        self._stop_btn.setEnabled(enabled and (key in self._active or key in self._uncertain))
        self._restart_btn.setEnabled(enabled)
        self._probe_btn.setEnabled(enabled and self._probe_cb is not None)
        self._delete_btn.setEnabled(can_change)

    def _sync_auto_check(self, item=None, _prev=None):
        item = item or self._list.currentItem()
        self._auto_check.blockSignals(True)
        self._auto_check.setChecked(
            bool(item and (item.data(_ROLE_ENTRY) or {}).get("auto")))
        self._auto_check.setEnabled(item is not None)
        self._auto_check.blockSignals(False)
        self._sync_action_buttons()

    def _on_auto_toggled(self, state):
        item = self._list.currentItem()
        if item is None:
            return
        self._status_revision += 1
        spec = dict(item.data(_ROLE_ENTRY) or {})
        spec["auto"] = bool(state)
        item.setData(_ROLE_ENTRY, spec)
        self._refresh_item(item)

    def _on_add(self):
        spec = self._add_form.spec()
        if not self._validate_rule(spec, self):
            return
        self._status_revision += 1
        self._list.setCurrentItem(self._add_item(spec))
        self._add_form.bind_port.clear()
        self._add_form.dest_port.clear()

    def _discover_ports(self, discover):
        if self._operation_running or self._batch_running:
            return
        self._operation_running = True
        self.setEnabled(False)
        try:
            listeners = discover()
        except Exception as exc:  # noqa: BLE001 — display the remote inspection error
            if not sip.isdeleted(self):
                QMessageBox.warning(self, t('remote.fwd_discover'), str(exc))
            return
        finally:
            if not sip.isdeleted(self):
                self._operation_running = False
                self.setEnabled(True)
                self._sync_action_buttons()
        if sip.isdeleted(self):
            return
        if not listeners:
            QMessageBox.information(self, t('remote.fwd_discover'), t('remote.fwd_discover_empty'))
            return
        endpoints = {f'[{host}]:{port}' if ':' in host else f'{host}:{port}': (host, port)
                     for host, port in listeners}
        selected, accepted = QInputDialog.getItem(
            self, t('remote.fwd_discover'), t('remote.fwd_discover_pick'),
            list(endpoints), 0, False)
        if accepted:
            host, port = endpoints[selected]
            form = self._add_form
            form.kind.setCurrentIndex(form.kind.findData('L'))
            form.bind_host.setText('127.0.0.1')
            form.bind_port.setText(str(port))
            form.dest_host.setText({'*': 'localhost', '0.0.0.0': '127.0.0.1', '::': '::1'}.get(host, host))
            form.dest_port.setText(str(port))
            form.bind_port.setFocus()
            form.bind_port.selectAll()

    def _validate_rule(self, spec, parent, excluded_item=None):
        error = ssh_control.forward_rule_error(spec)
        if not error:
            key = self.rule_key(spec)
            for index in range(self._list.count()):
                item = self._list.item(index)
                if item is not excluded_item and self.rule_key(item.data(_ROLE_ENTRY)) == key:
                    error = t("remote.fwd_duplicate")
                    break
        if error:
            QMessageBox.warning(parent, t("remote.fwd_title", host=self._alias), error)
        return not error

    def _show_rule_menu(self, pos):
        if self._batch_running or self._operation_running:
            return
        item = self._list.itemAt(pos)
        if item is None:
            return
        self._list.setCurrentItem(item)
        menu = QMenu(self)
        edit = menu.addAction(t("remote.fwd_edit"))
        if menu.exec(self._list.viewport().mapToGlobal(pos)) == edit:
            self._edit_rule(item)
        menu.deleteLater()

    def _edit_rule(self, item):
        editor = QDialog(self)
        editor.setWindowTitle(t("remote.fwd_edit"))
        layout = QVBoxLayout(editor)
        previous = item.data(_ROLE_ENTRY)
        form = _ForwardRuleForm(previous)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save |
                                   QDialogButtonBox.StandardButton.Cancel)
        layout.addWidget(buttons)

        def save():
            if self._replace_rule(item, form.spec(previous), editor):
                editor.accept()

        buttons.accepted.connect(save)
        buttons.rejected.connect(editor.reject)
        form.bind_port.setFocus()
        editor.exec()
        editor.deleteLater()

    def _replace_rule(self, item, spec, parent):
        if not self._validate_rule(spec, parent, item):
            return False
        previous = item.data(_ROLE_ENTRY)
        old_key, new_key = self.rule_key(previous), self.rule_key(spec)
        if new_key != old_key:
            self._refresh_independent_rule_states()
            if (self._states.get(old_key) in ('starting', 'stopping') or old_key in self._active
                    or (old_key in self._uncertain and not self._has_active_alternative(previous))):
                QMessageBox.information(parent, t("remote.fwd_edit"), t("remote.fwd_edit_stop_first"))
                return False
            for name, members in self._groups.items():
                self._groups[name] = list(dict.fromkeys(
                    new_key if member == old_key else member for member in members))
            self._states.pop(old_key, None)
            self._errors.pop(old_key, None)
            self._uncertain.discard(old_key)
        self._status_revision += 1
        item.setData(_ROLE_ENTRY, spec)
        self._refresh_item(item)
        self._sync_auto_check()
        return True

    def _refresh_independent_rule_states(self):
        # An automatic start can change a rule after the last timer refresh.
        # The independent backend's snapshot reads the application registry only.
        if self._independent and self._status_cb is not None:
            self._status_revision += 1
            self._apply_statuses(self._status_cb(self.rules()))

    def _on_delete(self):
        if self._batch_running or self._operation_running:
            return
        item = self._list.currentItem()
        if item is None:
            return
        spec = item.data(_ROLE_ENTRY)
        key = self.rule_key(spec)
        self._refresh_independent_rule_states()
        if self._states.get(key) in ('starting', 'stopping'):
            return
        if key in self._active or key in self._uncertain:
            # 删之前先撤掉，别留个孤儿监听；撤不掉就把规则留着（否则那个
            # 还挂在主连接上的监听就再也没人管了）
            if not self._apply_selected(True):
                return
        self._status_revision += 1
        self._list.takeItem(self._list.row(item))
        for name in self._groups:
            self._groups[name] = [member for member in self._groups[name] if member != key]
        self._states.pop(key, None)
        self._errors.pop(key, None)
        self._uncertain.discard(key)
        self._sync_group_status()
        self._sync_action_buttons()

    def _apply_selected(self, cancel: bool) -> bool:
        """挂/撤当前选中的规则。返回是否成功（失败已经弹过提示）。"""
        if self._batch_running:
            return False
        return self._apply_item(self._list.currentItem(), cancel)

    def _restart_selected(self):
        if self._batch_running:
            return False
        return self._apply_item(self._list.currentItem(), False, restart=True)

    def _probe_selected(self):
        item = self._list.currentItem()
        if (item is None or self._probe_cb is None or self._batch_running
                or self._operation_running):
            return False
        spec = item.data(_ROLE_ENTRY)
        error = ssh_control.forward_rule_error(spec)
        if error:
            QMessageBox.warning(self, t('remote.fwd_probe'), error)
            return False
        target = None
        if str(spec.get('type') or 'L').upper() == 'D':
            target, accepted = QInputDialog.getText(self, t('remote.fwd_probe'),
                                                   t('remote.fwd_probe_target_prompt'))
            if not accepted:
                return False
            try:
                forward_diagnostics.parse_target(target)
            except ValueError as exc:
                QMessageBox.warning(self, t('remote.fwd_probe'), str(exc))
                return False
        self._status_revision += 1
        self._operation_running = True
        self.setEnabled(False)
        try:
            result = self._probe_cb(spec, target)
            QMessageBox.information(self, t('remote.fwd_probe'), self._probe_text(spec, result))
            return True
        except Exception as exc:
            QMessageBox.warning(self, t('remote.fwd_probe'), str(exc))
            return False
        finally:
            self._operation_running = False
            self.setEnabled(True)
            self._sync_action_buttons()

    @staticmethod
    def _probe_text(spec, result):
        def describe(check):
            text = t('remote.fwd_probe_status_' + check.status)
            return text + (' — ' + check.detail if check.detail else '')
        type_key = {'L': 'remote.fwd_type_local', 'R': 'remote.fwd_type_remote',
                    'D': 'remote.fwd_type_socks'}[result.kind]
        heading = f'{t(type_key)} {result.listen_host}:{result.listen_port}'
        if result.kind != 'D':
            heading += f' → {result.target_host}:{result.target_port}'
        return '\n\n'.join([
            heading,
            t('remote.fwd_probe_forward', state=t('remote.fwd_state_' + result.forward_state)),
            t('remote.fwd_probe_listener_' + result.kind, host=result.listen_host,
              port=result.listen_port, result=describe(result.listener)),
            t('remote.fwd_probe_target_' + result.kind, host=result.target_host,
              port=result.target_port, result=describe(result.target)),
            t('remote.fwd_probe_note'),
        ])

    def _apply_item(self, item, cancel, errors=None, restart=False):
        if self._operation_running or item is None:
            return False
        self._status_revision += 1
        before = self._active.copy()
        self._operation_running = True
        self.setEnabled(False)
        try:
            spec = item.data(_ROLE_ENTRY)
            key = self.rule_key(spec)
            if key not in self._active and self._has_active_alternative(spec):
                self._uncertain.discard(key)
                if cancel:
                    self._set_rule_state(item, 'stopped')
                    return True
                error = t("remote.fwd_listener_in_use")
                self._set_rule_state(item, 'failed', error)
                if errors is not None:
                    errors.append(f"{ssh_control.forward_label(spec)}: {error}")
                else:
                    QMessageBox.warning(self, t("remote.fwd_title", host=self._alias), error)
                return False
            if restart and (key in self._active or key in self._uncertain):
                if not self._apply_item_impl(item, True, errors):
                    return False
            return self._apply_item_impl(item, cancel, errors)
        finally:
            self._operation_running = False
            self.setEnabled(not self._batch_running)
            self._sync_action_buttons()
            self._publish_active_delta(before)

    def _set_rule_state(self, item, state, error=''):
        key = self.rule_key(item.data(_ROLE_ENTRY))
        self._states[key] = state
        if error:
            self._errors[key] = error
        else:
            self._errors.pop(key, None)
        self._refresh_item(item)

    def _apply_item_impl(self, item, cancel, errors=None):
        if item is None or (self._cancel_cb if cancel else self._apply_cb) is None:
            return False
        spec = item.data(_ROLE_ENTRY)
        key = self.rule_key(spec)
        error = ssh_control.forward_rule_error(spec)
        if error:
            self._set_rule_state(item, 'invalid', error)
            if errors is not None:
                errors.append(f"{ssh_control.forward_label(spec)}: {error}")
            else:
                QMessageBox.warning(self, t('remote.fwd_title', host=self._alias), error)
            return False
        if (cancel and key not in self._active and key not in self._uncertain
                or not cancel and key in self._active):
            return True
        self._set_rule_state(item, 'stopping' if cancel else 'starting')
        try:
            (self._cancel_cb if cancel else self._apply_cb)(spec)
        except ssh_control.LocalPortBusy as e:
            self._set_rule_state(item, 'failed', str(e))
            if errors is not None:
                errors.append(f"{ssh_control.forward_label(spec)}: {e}")
                return False
            # 仅当前主连接上有本应用记录的同一条规则允许恢复。
            if cancel or self._force_cb is None or not e.recoverable:
                QMessageBox.warning(self, t("remote.fwd_title", host=self._alias), str(e))
                return False
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle(t("remote.fwd_title", host=self._alias))
            box.setText(str(e))
            box.setInformativeText(t("remote.fwd_port_busy_force"))
            force_btn = box.addButton(t("remote.fwd_force_btn"),
                                      QMessageBox.ButtonRole.AcceptRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            force_btn.setProperty("danger", True)
            box.exec()
            if box.clickedButton() is not force_btn:
                return False
            try:
                self._force_cb(spec)
            except Exception as e2:     # noqa: BLE001
                # Recovery may have cancelled the old listener before failing.
                self._active.discard(key)
                self._uncertain.add(key)
                self._set_rule_state(item, 'failed', str(e2))
                QMessageBox.warning(self, t("remote.fwd_title", host=self._alias), str(e2))
                return False
        except Exception as e:      # noqa: BLE001 — 原样告诉用户
            if isinstance(e.__cause__, subprocess.TimeoutExpired):
                self._uncertain.add(key)
                self._active.discard(key)
            if isinstance(e, ssh_control.MasterNotRunning):
                self._active.clear()
                for i in range(self._list.count()):
                    self._set_rule_state(self._list.item(i), 'stopped')
                self._uncertain.clear()
            self._set_rule_state(item, 'failed', str(e))
            if errors is not None:
                errors.append(f"{ssh_control.forward_label(spec)}: {e}")
            else:
                QMessageBox.warning(self, t("remote.fwd_title", host=self._alias), str(e))
            return False
        self._active.discard(key) if cancel else self._active.add(key)
        self._uncertain.discard(key)
        self._set_rule_state(item, 'stopped' if cancel else 'running')
        return True

    def accept(self):
        if not self._batch_running and not self._operation_running:
            super().accept()

    def reject(self):
        if not self._batch_running and not self._operation_running:
            super().reject()

    def event(self, event):
        if not self.isWindow() and event.type() == QEvent.Type.ShortcutOverride:
            # The editor shares the main window, but the main window's keys
            # must not run while the user is entering or selecting a rule.
            if event.modifiers() or event.key() == Qt.Key.Key_Escape:
                event.accept()
                return True
        return super().event(event)

    def keyPressEvent(self, event):
        if not self.isWindow() and event.matches(QKeySequence.StandardKey.Close):
            self.reject()
            return
        super().keyPressEvent(event)

    def focusNextPrevChild(self, forward):
        if self.isWindow():
            return super().focusNextPrevChild(forward)
        start = self.focusWidget() or self
        candidate = start
        while True:
            candidate = candidate.nextInFocusChain() if forward else candidate.previousInFocusChain()
            if candidate is start:
                return True
            if (self.isAncestorOf(candidate) and candidate.isVisible() and candidate.isEnabled()
                    and candidate.focusPolicy() & Qt.FocusPolicy.TabFocus):
                candidate.setFocus(Qt.FocusReason.TabFocusReason if forward else Qt.FocusReason.BacktabFocusReason)
                return True

    def _checked_keys(self):
        return [self.rule_key(self._list.item(i).data(_ROLE_ENTRY))
                for i in range(self._list.count())
                if self._list.item(i).checkState() == Qt.CheckState.Checked]

    def groups(self):
        return {name: list(keys) for name, keys in self._groups.items()}

    def selected_group(self):
        return self._group_combo.currentData() or ""

    def _reload_groups(self, selected=""):
        self._group_combo.blockSignals(True)
        self._group_combo.clear()
        self._group_combo.addItem(t("remote.fwd_group_custom"), "")
        for name in self._groups:
            self._group_combo.addItem(name, name)
        idx = self._group_combo.findData(selected)
        self._group_combo.setCurrentIndex(max(0, idx))
        self._group_combo.blockSignals(False)
        self._select_group()

    def _select_group(self, _index=-1):
        name = self.selected_group()
        if name:
            members = set(self._groups[name])
            self._list.blockSignals(True)
            try:
                for i in range(self._list.count()):
                    item = self._list.item(i)
                    item.setCheckState(Qt.CheckState.Checked if self.rule_key(
                        item.data(_ROLE_ENTRY)) in members else Qt.CheckState.Unchecked)
            finally:
                self._list.blockSignals(False)
        self._group_update.setEnabled(bool(name))
        self._group_delete.setEnabled(bool(name))
        self._sync_group_status()

    def _sync_group_status(self, *_args):
        keys = self._checked_keys()
        name = self.selected_group()
        changed = name and set(keys) != set(self._groups.get(name, []))
        self._group_status.setText(t("remote.fwd_group_selection", n=len(keys))
                                   + (t("remote.fwd_group_unsaved") if changed else ""))

    def _check_all(self, checked):
        self._list.blockSignals(True)
        try:
            for i in range(self._list.count()):
                self._list.item(i).setCheckState(
                    Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        finally:
            self._list.blockSignals(False)
        self._sync_group_status()

    def _persist_state(self):
        try:
            if self._save_cb is not None and self._save_cb(
                    self.rules(), self.groups(), self.selected_group()) is False:
                raise RuntimeError(t("remote.fwd_group_save_failed"))
        except Exception as exc:
            QMessageBox.warning(self, t("remote.fwd_title", host=self._alias), str(exc))
            return False
        return True

    def _save_group_as(self):
        if not self._checked_keys():
            QMessageBox.information(self, t("remote.fwd_group"), t("remote.fwd_group_empty"))
            return
        name, ok = QInputDialog.getText(self, t("remote.fwd_group_save_as"),
                                       t("remote.fwd_group_name"))
        name = name.strip()
        if not ok or not name:
            return
        if name in self._groups:
            QMessageBox.warning(self, t("remote.fwd_group"), t("remote.fwd_group_duplicate"))
            return
        old = self.selected_group()
        self._groups[name] = self._checked_keys()
        self._reload_groups(name)
        if not self._persist_state():
            del self._groups[name]
            self._reload_groups(old)

    def _update_group(self):
        name = self.selected_group()
        if not name:
            return
        if not self._checked_keys():
            QMessageBox.information(self, t("remote.fwd_group"), t("remote.fwd_group_empty"))
            return
        previous = self._groups[name]
        self._groups[name] = self._checked_keys()
        if not self._persist_state():
            self._groups[name] = previous
        self._sync_group_status()

    def _delete_group(self):
        name = self.selected_group()
        if not name:
            return
        old = self.groups()
        del self._groups[name]
        self._reload_groups()
        if not self._persist_state():
            self._groups = old
            self._reload_groups(name)

    def _on_rules_reordered(self, *_args):
        # InternalMove preserves item metadata, check states, and active identities.
        self._status_revision += 1
        self._persist_state()

    def _apply_checked(self, cancel):
        if self._batch_running or self._operation_running:
            return
        items = [self._list.item(i) for i in range(self._list.count())
                 if self._list.item(i).checkState() == Qt.CheckState.Checked]
        if not items:
            QMessageBox.information(self, t("remote.fwd_group"), t("remote.fwd_group_empty"))
            return
        errors = []
        done = skipped = 0
        self._batch_running = True
        self.setEnabled(False)
        try:
            for item in items:
                key = self.rule_key(item.data(_ROLE_ENTRY))
                if key not in self._uncertain and self._is_item_active(item) != cancel:
                    skipped += 1
                    continue
                if self._apply_item(item, cancel, errors):
                    done += 1
        finally:
            self.setEnabled(True)
            self._batch_running = False
            self._sync_action_buttons()
        summary = t("remote.fwd_group_result", done=done, skipped=skipped, failed=len(errors))
        self._group_status.setText(summary)
        if errors:
            QMessageBox.warning(self, t("remote.fwd_group"), summary + "\n\n" + "\n".join(errors))

    def rules(self) -> list:
        return [self._list.item(i).data(_ROLE_ENTRY)
                for i in range(self._list.count())]

    def active_keys(self) -> set:
        return set(self._active)


class _HostAliasDelegate(QStyledItemDelegate):
    """主机列表原地重命名：编辑框只显示/编辑「别名」而非整条 "🖥 alias  target"。

    提交时不写回 item 文本（显示是带图标和地址的组合），而是交给 panel 改写
    ~/.ssh/config（或内存主机）并刷新列表。
    """

    def __init__(self, panel):
        super().__init__(panel)
        self._panel = panel

    def _badge_rect(self, option, badge):
        view = self._panel._hosts_list
        rect = option.rect.intersected(view.viewport().rect())
        badge_option = QStyleOptionViewItem(option)
        badge_option.text = badge
        badge_option.features |= QStyleOptionViewItem.ViewItemFeature.HasDisplay
        width = view.style().sizeFromContents(
            QStyle.ContentsType.CT_ItemViewItem, badge_option, QSize(), view
        ).width()
        rect.setLeft(max(rect.left(), rect.right() - width + 1))
        return rect

    def paint(self, painter, option, index):
        badge = index.data(_ROLE_FORWARD_BADGE)
        if not badge:
            super().paint(painter, option, index)
            return
        row = QStyleOptionViewItem(option)
        self.initStyleOption(row, index)
        badge_rect = self._badge_rect(row, badge)
        style = self._panel._hosts_list.style()
        row.text = index.data(_ROLE_HOST_BASE_LABEL)
        label_rect = row.rect
        label_rect.setRight(badge_rect.left() - 1)
        row.rect = label_rect
        row.textElideMode = Qt.TextElideMode.ElideRight
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, row, painter, option.widget)
        row.rect = badge_rect
        row.text = badge
        row.displayAlignment = Qt.AlignmentFlag.AlignCenter
        row.textElideMode = Qt.TextElideMode.ElideNone
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, row, painter, option.widget)

    def updateEditorGeometry(self, editor, option, index):
        super().updateEditorGeometry(editor, option, index)
        badge = index.data(_ROLE_FORWARD_BADGE)
        if badge:
            rect = editor.geometry().intersected(self._panel._hosts_list.viewport().rect())
            rect.setRight(self._badge_rect(option, badge).left() - 1)
            editor.setGeometry(rect)

    def createEditor(self, parent, option, index):
        editor = QLineEdit(parent)
        # 深色主题下必须显式给编辑框配色，否则默认是深底深字，回车后完全看不清。
        editor.setStyleSheet("""
            QLineEdit {
                background-color: #2d2d44;
                color: #ffffff;
                border: 1px solid #667eea;
                border-radius: 3px;
                padding: 1px 4px;
                selection-background-color: #667eea;
                selection-color: #ffffff;
            }
        """)
        return editor

    def setEditorData(self, editor, index):
        host = index.data(_ROLE_ENTRY)
        if isinstance(editor, QLineEdit) and host is not None:
            editor.setText(host.alias)
            # 全选，方便直接输入覆盖（延后一拍，绕开 view 打开编辑器后的内部 selectAll）
            QTimer.singleShot(0, editor.selectAll)
        else:
            super().setEditorData(editor, index)

    def setModelData(self, editor, model, index):
        host = index.data(_ROLE_ENTRY)
        if not isinstance(editor, QLineEdit) or host is None:
            super().setModelData(editor, model, index)
            return
        new_alias = editor.text().strip()
        if new_alias and new_alias != host.alias:
            panel = self._panel
            # 延后执行：重建列表会删掉正在关闭的编辑器/条目，放到下一轮事件循环更安全
            QTimer.singleShot(0, lambda: panel._apply_host_rename(host, new_alias))


class _HostListWidget(explorer_common.DelayedRenameMixin, QListWidget):
    """主机列表：手动排序模式下支持内部拖拽改顺序；Enter/F2 或 Finder 式单击原地
    重命名别名；双击保留给「连接」。

    用 dropEvent 覆写在拖放完成后发 rows_reordered，比连 model().rowsMoved
    可靠——QListWidget 的 InternalMove 在不少 Qt 版本里是「删除+插入」实现，
    根本不发 rowsMoved。
    """
    rows_reordered = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # 关掉自动编辑触发：否则条目一旦可编辑，双击/点已选中项会「自动进入编辑」，
        # 和「双击=连接」冲突。改为完全由我们显式控制（Enter/F2 + 延迟单击）。
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        # Finder 风格：单击已选中的条目 → 延迟进入原地重命名；双击则取消、走连接。
        self._pending_rename_item = None
        self._rename_timer = QTimer(self)
        self._rename_timer.setSingleShot(True)
        self._rename_timer.timeout.connect(self._fire_pending_rename)

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        if dx:
            # Qt normally copies the old pixels, including the pinned badges.
            self.viewport().update()

    def dropEvent(self, event):
        super().dropEvent(event)
        self.rows_reordered.emit()

    # ----- 原地重命名交互 -----

    def _cancel_pending_rename(self):
        self._rename_timer.stop()
        self._pending_rename_item = None

    def _fire_pending_rename(self):
        item = self._pending_rename_item
        self._pending_rename_item = None
        if item is None:
            return
        try:
            if sip.isdeleted(self) or sip.isdeleted(item):
                return
        except Exception:
            logger.debug("_fire_pending_rename: suppressed exception", exc_info=True)
        # 仍是唯一选中项才进入编辑（延迟期间用户可能已切走 / 双击已连接）
        if self.row(item) >= 0 and item.isSelected() and len(self.selectedItems()) == 1:
            self.editItem(item)

    def keyPressEvent(self, event):
        # 选中单台主机时，Enter / F2 → 原地编辑别名（配合 _HostAliasDelegate 只改 alias）。
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
            items = self.selectedItems()
            if len(items) == 1 and items[0].data(_ROLE_ENTRY) is not None:
                item = items[0]
                self._cancel_pending_rename()
                # 延迟到下一个事件循环再开编辑器：在 Linux 上，keyPressEvent 内同步开的
                # 编辑器会被同一次回车事件继续派发/键释放立刻关掉（表现为回车没反应）。
                QTimer.singleShot(0, lambda it=item: self._safe_edit(it))
                event.accept()
                return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        # Finder 式：左键无修饰点中「本次点击前已是唯一选中项」的主机 → 等双击窗口
        # 过后再进入重命名。这样第一次点只选中，再点（单击）才编辑；双击则由
        # mouseDoubleClickEvent 取消，走「连接」。
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            item = self.itemAt(event.position().toPoint())
            if item is not None and item.data(_ROLE_ENTRY) is not None:
                if item.isSelected() and len(self.selectedItems()) == 1:
                    self._pending_rename_item = item
                    self._rename_timer.start(QApplication.doubleClickInterval() + 80)
                else:
                    self._cancel_pending_rename()
            else:
                self._cancel_pending_rename()
        else:
            self._cancel_pending_rename()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        # 双击 → 取消延迟重命名，让 itemDoubleClicked 走「连接」。
        self._cancel_pending_rename()
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        # 按住左键拖动（可能是拖拽改序）→ 取消延迟重命名。
        if (event.buttons() & Qt.MouseButton.LeftButton
                and self._pending_rename_item is not None):
            self._cancel_pending_rename()
        super().mouseMoveEvent(event)

    def _safe_edit(self, item):
        try:
            if sip.isdeleted(self) or sip.isdeleted(item):
                return
        except Exception:
            logger.debug("_safe_edit: suppressed exception", exc_info=True)
        # 条目仍存在且仍是当前选中项才编辑
        if self.row(item) >= 0:
            self.editItem(item)


class _RemoteFileItem(QTreeWidgetItem):
    # Qt's native sort keeps persistent indexes, selections and expanded children.
    sort_rank = 0

    def __lt__(self, other):
        return self.sort_rank < getattr(other, 'sort_rank', 0)


class _RemoteTreeWidget(explorer_common.DelayedRenameMixin, explorer_common.NewFolderShortcutMixin,
                        explorer_common.FileTreeMarksMixin, QTreeWidget):
    """支持文件拖入（上传）/ 拖出（下载到临时文件后给外部 URL）的远程文件树。
    并支持**内部**拖拽（同一棵远程树里把文件/目录移动到另一个文件夹）。

    panel: 反向引用 RemoteExplorerPanel，用于实际执行 SFTP 上传/下载/move。
    """

    # 内部拖拽用的私有 MIME 类型：标识这次 drag 起源于自己这棵树
    REMOTE_PATHS_MIME = "application/x-stellar-remote-paths"

    def __init__(self, panel):
        super().__init__()
        self._panel = panel
        self._init_file_marks()
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QTreeWidget.DragDropMode.DragDrop)
        # 多选：单击=选中一个，Shift+点击=连续区间选择，
        # Cmd（macOS）/ Ctrl（其他平台）+ 点击=切换单个选中
        self.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)

        # 编辑触发：只允许 F2 / 代码触发，双击保留给"进入目录 / 打开文件"
        self.setEditTriggers(QAbstractItemView.EditTrigger.EditKeyPressed)

        # Finder 风格：单击已选中的条目 → 延迟进入原地重命名
        self._pending_rename_item = None  # QTreeWidgetItem 或 None
        self._rename_timer = QTimer(self)
        self._rename_timer.setSingleShot(True)
        self._rename_timer.timeout.connect(self._fire_pending_rename)

    def _file_mark_entry(self, index):
        entry = index.data(_ROLE_ENTRY)
        return (entry.name, entry.is_dir) if entry is not None else None

    # ----- 原地重命名键鼠交互 -----

    def _cancel_pending_rename(self):
        self._rename_timer.stop()
        self._pending_rename_item = None

    def _fire_pending_rename(self):
        item = self._pending_rename_item
        self._pending_rename_item = None
        if item is None:
            return
        try:
            if sip.isdeleted(item):
                return
        except Exception:
            logger.debug("_fire_pending_rename: suppressed exception", exc_info=True)
        # 仍是唯一选中项时才进入编辑，避免延迟期间用户已切走
        if item.isSelected() and len(self.selectedItems()) == 1:
            self.editItem(item, 0)

    def _new_folder_from_selection(self):
        panel = self._panel
        item = self.currentItem()
        entry = item.data(0, _ROLE_ENTRY) if item and item.isSelected() else None
        path, parent = (panel._tree_creation_target(entry, item) if entry
                        else (panel._current_path, None))
        panel._new_folder_at(path, parent)

    def _editable_single_selection(self) -> Optional["QTreeWidgetItem"]:
        sel = self.selectedItems()
        if len(sel) != 1:
            return None
        item = sel[0]
        # 仅当条目挂着 RemoteEntry 时才允许重命名（占位 "…" 没有 entry）
        if item.data(0, _ROLE_ENTRY) is None:
            return None
        return item

    def keyPressEvent(self, event):
        key = event.key()
        mods = event.modifiers()

        # Delete 或 Cmd+Backspace（macOS Finder 风格）→ 批量删除选中项
        # Qt 在 macOS 上把 Cmd 映射到 ControlModifier，跨平台都用 Control 判定。
        is_delete = (key == Qt.Key.Key_Delete) or (
            key == Qt.Key.Key_Backspace
            and bool(mods & Qt.KeyboardModifier.ControlModifier)
        )
        if is_delete:
            entries = []
            seen = set()
            for it in self.selectedItems():
                e: RemoteEntry = it.data(0, _ROLE_ENTRY)
                if e is None or e.path in seen:
                    continue
                seen.add(e.path)
                entries.append((e, it))
            if entries:
                self._cancel_pending_rename()
                self._panel._delete_entries(entries)
                event.accept()
                return

        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
            item = self._editable_single_selection()
            if item is not None:
                self._cancel_pending_rename()
                self.editItem(item, 0)
                event.accept()
                return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            pos = event.position().toPoint()
            item = self.itemAt(pos)
            if item is not None and item.data(0, _ROLE_ENTRY) is not None:
                # 该项在本次点击前已是唯一选中项 → 等双击窗口结束后进入重命名
                was_only_selected = (
                    item.isSelected() and len(self.selectedItems()) == 1
                )
                if was_only_selected and self._hits_entry_name(self.indexAt(pos), pos):
                    self._pending_rename_item = item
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
        # 双击 → 取消延迟重命名，让 itemDoubleClicked 走打开/进入目录
        self._cancel_pending_rename()
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        # 按住左键拖动（可能是拖拽）→ 取消延迟重命名
        if (event.buttons() & Qt.MouseButton.LeftButton
                and self._pending_rename_item is not None):
            self._cancel_pending_rename()
        super().mouseMoveEvent(event)

    # ----- 工具 -----

    def _alive(self) -> bool:
        """C++ 对象是否仍存活。PyQt6 在 widget 被销毁后，留下的 Python wrapper
        访问任何成员都会抛 `RuntimeError: wrapped C/C++ object ... has been deleted`，
        而且这个异常如果发生在 Qt 内部回调（如 startDrag）里，PyQt 会 abort 进程。
        所有的事件回调入口先 check 一下。"""
        try:
            return not sip.isdeleted(self)
        except Exception:
            return False

    def _is_internal_drag(self, event) -> bool:
        try:
            return event.source() is self and event.mimeData().hasFormat(self.REMOTE_PATHS_MIME)
        except RuntimeError:
            return False

    # ----- 接收外部文件 → 上传 / 内部拖拽 → 移动 -----

    def dragEnterEvent(self, event):
        if not self._alive():
            return
        try:
            if self._is_internal_drag(event):
                event.setDropAction(Qt.DropAction.MoveAction)
                event.accept()
            elif event.mimeData().hasUrls():
                event.acceptProposedAction()
            else:
                super().dragEnterEvent(event)
        except RuntimeError:
            # widget 在 event 处理过程中被销毁
            return

    def dragMoveEvent(self, event):
        if not self._alive():
            return
        try:
            if self._is_internal_drag(event):
                event.setDropAction(Qt.DropAction.MoveAction)
                event.accept()
            elif event.mimeData().hasUrls():
                event.acceptProposedAction()
            else:
                super().dragMoveEvent(event)
        except RuntimeError:
            return

    def dropEvent(self, event):
        if not self._alive():
            return
        try:
            # 解析落点目标目录（内部、外部都要用）
            target_item = self.itemAt(event.position().toPoint())
            target_dir = None
            if target_item is not None:
                entry: RemoteEntry = target_item.data(0, _ROLE_ENTRY)
                if entry and entry.is_dir:
                    target_dir = entry.path
                elif entry:
                    target_dir = posixpath.dirname(entry.path.rstrip("/")) or "/"
            if not target_dir:
                target_dir = self._panel._current_path

            # ---- 内部拖拽：远端 → 远端 移动 ----
            if self._is_internal_drag(event):
                raw = bytes(event.mimeData().data(self.REMOTE_PATHS_MIME)).decode("utf-8", "replace")
                src_paths = [p for p in raw.splitlines() if p]
                if not src_paths:
                    event.ignore()
                    return
                event.setDropAction(Qt.DropAction.MoveAction)
                event.accept()
                self._panel._handle_internal_move(src_paths, target_dir, target_item)
                return

            # ---- 外部拖入：本地文件 → 上传 ----
            if not event.mimeData().hasUrls():
                super().dropEvent(event)
                return
            urls = event.mimeData().urls()
            local_paths = []
            for u in urls:
                if u.isLocalFile():
                    p = u.toLocalFile()
                    if p:
                        local_paths.append(p)
            if not local_paths:
                event.ignore()
                return
            event.acceptProposedAction()
            self._panel._upload_paths(local_paths, target_dir, target_item)
        except RuntimeError:
            return

    # ----- 拖出 -----

    def startDrag(self, supported_actions):
        """启动拖拽 —— 必须立即返回，且必须对 widget 已销毁场景免疫。

        触发场景：用户关掉了 tab/窗口时，Qt 可能已经把 _RemoteTreeWidget 的
        C++ 对象 deleteLater，但仍有一个 pending mouseMoveEvent 触发了
        startDrag —— Python wrapper 还在，但 self.selectedItems() 等任何方法
        都会抛 RuntimeError，未捕获就会让 PyQt abort 进程，所有窗口跟着崩。
        """
        if not self._alive():
            return
        try:
            items = self.selectedItems()
            if not items:
                return
            entries = [it.data(0, _ROLE_ENTRY) for it in items]
            entries = [e for e in entries if e is not None]
            if not entries:
                return

            mime = QMimeData()
            paths_text = "\n".join(e.path for e in entries)
            # 私有 MIME：dropEvent 用来识别"这次 drag 来自本树"
            mime.setData(self.REMOTE_PATHS_MIME, paths_text.encode("utf-8"))
            # 顺手提供 plain text，把远端路径拖进终端/编辑器即得到字符串
            mime.setText(paths_text)

            drag = QDrag(self)
            drag.setMimeData(mime)
            drag.exec(Qt.DropAction.MoveAction)
        except RuntimeError:
            # widget 在 drag 启动过程中被销毁
            return


class _RemoteItemDelegate(QStyledItemDelegate):
    """Use the remote entry name for inline editing and submit renames over SFTP."""

    def __init__(self, panel, parent=None):
        super().__init__(parent)
        self._panel = panel

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        entry = index.data(_ROLE_ENTRY)
        if entry is not None and entry.name.startswith('.'):
            option.palette.setColor(option.palette.ColorRole.Text, self._panel._tree.mark_color)

    def setEditorData(self, editor, index):
        item = self._panel._tree.itemFromIndex(index) if index.isValid() else None
        entry: Optional[RemoteEntry] = (
            item.data(0, _ROLE_ENTRY) if item is not None else None
        )
        if entry is not None and isinstance(editor, QLineEdit):
            # Qt calls setEditorData again when a poll updates metadata on this row.
            if editor.property('remoteRenamePath') == entry.path:
                return
            editor.setProperty('remoteRenamePath', entry.path)
            editor.setText(entry.name)
            # 默认只选中"基名"部分，避免误改扩展名；目录或无扩展名时全选
            if entry.is_dir:
                editor.selectAll()
                return
            stem, ext = posixpath.splitext(entry.name)
            if not ext or not stem:
                editor.selectAll()
                return
            sel_len = utf16_length(stem)

            def _apply():
                try:
                    editor.setSelection(0, sel_len)
                except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
                    pass

            # 推到事件队列末尾，避免被 Qt item-view 内部的 show/focus 流程覆盖
            QTimer.singleShot(0, _apply)
            return
        super().setEditorData(editor, index)

    def setModelData(self, editor, model, index):
        item = self._panel._tree.itemFromIndex(index) if index.isValid() else None
        entry: Optional[RemoteEntry] = (
            item.data(0, _ROLE_ENTRY) if item is not None else None
        )
        if entry is None or not isinstance(editor, QLineEdit):
            super().setModelData(editor, model, index)
            return
        # 让 panel 异步走 SFTP rename，成功后会刷新父目录把条目重建出来。
        new_name = editor.text().strip()
        self._panel._do_inline_rename(entry, item, new_name)


class RemoteExplorerPanel(QWidget, explorer_common.TransferJobHost):
    """远程文件浏览面板"""

    # 信号：请求在编辑器中打开一个已下载到本地临时位置的远程文件
    # 参数: (host_alias, remote_path, local_temp_path, session)
    file_open_requested = pyqtSignal(str, str, str, object)
    # 错误展示（让主窗口统一弹消息或刷新状态栏）
    error_occurred = pyqtSignal(str)
    # 主机连接成功 → 主窗口可以开一个 SSH 终端 tab 进去
    # 参数: HostConfig
    host_connected = pyqtSignal(object)
    # 在指定远程目录打开 SSH 终端（右键菜单触发）
    # 参数: (HostConfig, remote_path)
    open_terminal_at = pyqtSignal(object, str)
    # 在新独立窗口中连接该主机（右键菜单触发）
    # 参数: HostConfig
    open_in_new_window = pyqtSignal(object)
    # —— 内部信号：用于把 SSH 工作线程的结果安全派发回 UI 线程
    # （直接 QTimer.singleShot 在没有事件循环的工作线程里不会触发）
    _recovery_finished = pyqtSignal(object, str)
    _auto_forwards_finished = pyqtSignal(object, object, object)
    _root_loaded = pyqtSignal(object, int, list)
    _root_failed = pyqtSignal(object, int, object, bool)
    _top_level_ready = pyqtSignal(list)
    _subtree_ready = pyqtSignal(object, int, list)    # (parent_item, req_gen, entries)
    _subtree_failed = pyqtSignal(object, int, str)    # (parent_item, req_gen, error_msg)
    _local_download_finished = pyqtSignal(object, str, str, str)
    _error_signal = pyqtSignal(str)
    _file_downloaded = pyqtSignal(str, str, str, bytes)  # host_alias, remote_path, local_path, data
    _file_ready = pyqtSignal(str, str, str)  # host_alias, remote_path, local_path (流式下载完成)
    _download_progress = pyqtSignal(str, 'qint64', 'qint64', object)  # remote_path, bytes_done, bytes_total
    _stat_resolved = pyqtSignal(object, str)          # (entry, requested_path)
    _file_change_finished = pyqtSignal(object, object, object, object)  # session, callback, result, error
    _auto_refresh_result = pyqtSignal(object, int, str, object, object)  # session, root generation, path, subtree, entries
    _search_result_signal = pyqtSignal(int, list, bool, bool)  # gen, items, truncated, searching
    _search_fallback_signal = pyqtSignal(int, object)
    # 剪贴板预下载（worker → UI）：进度变化 / 全部完成。必须用信号跨线程，
    # 不能用 QTimer.singleShot —— 后者在无事件循环的 worker 线程里不会触发。
    _clipboard_stage_tick = pyqtSignal(str, object, str)
    _clipboard_stage_finalize = pyqtSignal(str, object, str, object, str)

    # 远程递归搜索上限：命中数 / 已扫描目录数 / 最大深度。
    # 两条搜索路径使用相同范围；达到范围或时间上限时明确提示未扫描完整。
    _SEARCH_MAX_RESULTS = 500
    _SEARCH_MAX_DIRS = 600
    _SEARCH_MAX_DEPTH = 6

    def __init__(self, theme: Optional[dict] = None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.theme = theme or {}
        self._session: Optional[SSHSession] = None
        # 上一次成功连接的主机，供断线提示使用。
        self._last_connected_host: Optional[HostConfig] = None
        # 同一会话只弹一次重连框（多个并发 future 都 fail 时不刷屏）
        self._reconnect_dialog_open: bool = False
        self._current_path: str = "/"
        # 成功验证的密码仅在内存中复用，按目标地址、端口、账号及跳板区分。
        self._cached_passwords: dict[tuple, str] = {}
        self._connecting_session = None
        self._recovering_session = None
        self._restore_path = None
        self._auth_cancelled = False
        self._prompt_lock = threading.Lock()
        # 「主连接是旧档但有终端搭车、没重建」已经提示过的主机：提示只发一次
        self._pre_qos_notified: set = set()
        # MFA（一次性动态码）登录：登录框里预先收好的答案，认证回调直接拿它作答，
        # 不再在认证中途弹框——人在框里翻手机的几十秒足够撞上 SSH 认证超时。
        # 只在内存里活到本次认证结束，用过即擦，绝不落盘。
        self._pending_mfa: Optional[dict] = None
        # 本次连接是不是「复用已有主连接」的尝试（失败了要转去要新码，不弹错误框）
        self._mfa_reuse_attempt = False
        # alias -> 已生效的端口转发 key 集合。转发挂在 ssh 主连接上，主连接是
        # 进程级的（control socket），所以状态也按进程共享：多窗口各有一个
        # 面板，A 窗口挂的转发 B 窗口的主机列表同样要标出来
        self._active_forwards: dict[str, set] = _ACTIVE_FORWARDS
        self._mfa_lock = threading.Lock()   # 认证回调在 SSH 工作线程上读它
        # 主连接空闲保持：0 = 不自动断开；>0 时空闲超过该秒数就断开，
        # 下次操作需要重新 MFA 登录（动态码有效期只撑一次认证）
        self._mfa_keep_secs = 0
        # 连上后是否照常开 SSH 终端标签。终端是另一条连接，MFA 主机会再要一次
        # 动态码 —— 只在用户于 MFA 登录框里明确勾选时才开（普通主机不受影响）。
        self._mfa_open_terminal = True
        self._last_activity = time.monotonic()
        self._hosts: list[HostConfig] = []
        # 主窗口可用 set_extra_hosts() 注入手工添加的主机
        self._extra_hosts: list[HostConfig] = []
        # 维护已下载的临时文件 -> (host_alias, remote_path) 映射，
        # 便于编辑器保存时调度上传
        self.latest_editor_open = None
        self._open_temp_map: dict[str, tuple[str, str]] = {}
        self.file_sync = RemoteFileSync(self._editor_session_for, self)
        self.file_sync.released.connect(self._forget_remote_mapping)
        self.file_sync.preparation_failed.connect(self._on_preparation_failed)
        # local_path -> 发起下载时所用的 session（回调时 self._session 可能已切换/断开）
        self._open_session_map: dict[str, "SSHSession"] = {}
        # 新建文件/文件夹后，等刷新把它装进树里再原地重命名（不弹窗）
        self._pending_edit: Optional[tuple[str, str, bool]] = None  # root, created path, started with tree focus
        # 是否显示隐藏文件（以点开头），从配置读取，默认显示
        self._show_hidden = self._load_show_hidden()
        self._forward_on_toolbar = app_config.read_config().get(self.CONFIG_KEY_FORWARD_TOOLBAR) is True
        # 排序方式（默认按名称升序，文件夹始终置顶），从配置读取
        self._sort_key, self._sort_desc = self._load_sort()
        # 主机列表排序模式（manual/alias/host），从配置读取
        self._host_sort = self._load_host_sort()
        # 文件搜索状态：generation 用于丢弃过期/已取消的后台结果
        self._search_gen = 0

        self._setup_ui()
        self._apply_theme()
        self._reload_hosts()
        _FORWARD_PANELS.add(self)
        if independent_forward.is_supported():
            app = QApplication.instance()
            if not app.property('stellarTunnelCleanup'):
                app.aboutToQuit.connect(independent_forward.tunnels.close)
                app.setProperty('stellarTunnelCleanup', True)
            self._independent_badge_timer = QTimer(self)
            self._independent_badge_timer.setInterval(1000)
            self._independent_badge_timer.timeout.connect(self._refresh_independent_badges)
            self._independent_badge_timer.start()

        # 内部跨线程信号 → UI 线程槽（QueuedConnection 自动应用）
        self._recovery_finished.connect(self._on_recovery_finished)
        self._auto_forwards_finished.connect(self._report_applied_forwards)
        self._root_loaded.connect(self._on_root_loaded)
        self._root_failed.connect(self._on_root_failed)
        self._top_level_ready.connect(self._apply_top_level)
        self._subtree_ready.connect(self._apply_children)
        self._subtree_failed.connect(self._on_subtree_failed)
        self._local_download_finished.connect(self._on_local_download_finished)
        self._error_signal.connect(self._toast_error)
        self._file_downloaded.connect(self._on_file_downloaded)
        self._file_ready.connect(self._on_file_ready)
        self._download_progress.connect(self._on_download_progress)
        self._clipboard_stage_tick.connect(self._on_clipboard_stage_tick)
        self._clipboard_stage_finalize.connect(self._on_clipboard_stage_finalize)
        # 节流下载进度文案：paramiko 回调每个 chunk 都触发，UI 100ms 一次足够
        self._last_progress_emit_ts = 0.0
        # 下载测速：滑动窗口算瞬时速率 + 平均速率估剩余时间（按当前文件）
        self._dl_rate = _TransferRateTracker()
        self._stat_resolved.connect(self._on_stat_resolved)
        self._auto_refresh_result.connect(self._on_auto_refresh_result)

        # 自动刷新（轮询）：连接后启动，断开/隐藏时停。
        # - 周期 10s；每次只重发那些当前可见（根 + 已展开）的目录的 listdir
        # - 同 fingerprint（name+is_dir 集合）则不动；变化时做增量 add/remove，
        #   绝不重建整棵子树，避免毁掉用户的展开/选中状态。
        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.setInterval(10_000)
        self._auto_refresh_timer.timeout.connect(self._auto_refresh_tick)
        self._auto_refresh_pending: int = 0  # 本轮还在 in-flight 的 listdir 个数
        # 顶层 listdir 的代次：慢结果后到时用它作废，别盖掉新目录的内容
        self._displayed_root = None
        self._root_listing_pending = False
        self._top_level_gen: int = 0
        self._auto_refresh_fingerprints: dict[str, frozenset] = {}
        # 主连接空闲看门狗（只对设了保持时长的 MFA 会话生效）：每分钟看一眼，
        # 空闲超时就主动断开，避免一条已认证的堡垒机连接无限期挂着。
        self._idle_timer = QTimer(self)
        self._idle_timer.setInterval(60_000)
        self._idle_timer.timeout.connect(self._check_idle_timeout)

        self._file_change_finished.connect(self._on_file_change_finished)
        self._password_prompt_signal.connect(self._show_auth_prompt)
        self._prompt_expired.connect(self._dismiss_prompt)
        self._interactive_prompt_signal.connect(self._show_auth_prompt)
        self._search_result_signal.connect(self._on_search_results)
        self._search_fallback_signal.connect(self._search_step, Qt.ConnectionType.QueuedConnection)

        # 搜索输入防抖：停止输入 300ms 后才发起递归搜索
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(300)
        self._search_timer.timeout.connect(self._start_search)

    # ---------- UI ----------

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 顶部标题栏
        self._header = QFrame()
        self._header.setFixedHeight(36)
        h_layout = QHBoxLayout(self._header)
        h_layout.setContentsMargins(10, 0, 8, 0)
        h_layout.setSpacing(6)

        self._title_label = QLabel(t("remote.title"))
        self._title_label.setStyleSheet("font-weight: bold;")
        h_layout.addWidget(self._title_label)

        self._subtitle_label = QLabel("")
        self._subtitle_label.setStyleSheet("color: #888;")
        # 关键：下载进度文案频繁更新到这个 label。如果让它的 sizeHint 随文字
        # 变长 / 变短，整个 header / 父 splitter 都会跟着 reflow，看起来像窗口
        # 一直在轻微抖动。Ignored 水平策略 = "我不在意我的首选宽度，layout 给我
        # 多少我用多少"，文字变化不再触发布局重算。
        self._subtitle_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred,
        )
        self._subtitle_label.setMinimumWidth(0)
        h_layout.addWidget(self._subtitle_label, 1)  # 占据中间剩余空间
        # （原来这里有 addStretch；现在交给上面 stretch=1 的 label 接管）

        # 传输进度窗口被收起时才出现：点一下把窗口叫回来
        self._transfer_chip = QPushButton(t("transfer.reopen"))
        self._transfer_chip.setFixedHeight(22)
        self._transfer_chip.setToolTip(t("transfer.reopen_tooltip"))
        self._transfer_chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self._transfer_chip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._transfer_chip.clicked.connect(self._reopen_transfer_job)
        self._transfer_chip.hide()
        h_layout.addWidget(self._transfer_chip)

        # 三个统一风格的矢量线条图标按钮（图标在 _apply_theme 里按主题色绘制）
        self._reload_btn = QPushButton()
        self._reload_btn.setFixedSize(28, 28)
        self._reload_btn.setIconSize(QSize(16, 16))
        self._reload_btn.setToolTip(t("remote.refresh_hosts"))
        self._reload_btn.clicked.connect(self._reload_hosts)
        h_layout.addWidget(self._reload_btn)

        self._add_btn = QPushButton()
        self._add_btn.setFixedSize(28, 28)
        self._add_btn.setIconSize(QSize(16, 16))
        self._add_btn.setToolTip(t("remote.add_host"))
        self._add_btn.clicked.connect(self._on_add_host_clicked)
        h_layout.addWidget(self._add_btn)

        # 连接后切回主机列表，连接其它主机（不断开当前会话）
        self._hosts_btn = QPushButton()
        self._hosts_btn.setFixedSize(28, 28)
        self._hosts_btn.setIconSize(QSize(16, 16))
        self._hosts_btn.setToolTip(t("remote.hosts_view"))
        self._hosts_btn.clicked.connect(self._toggle_hosts_view)
        self._hosts_btn.hide()
        h_layout.addWidget(self._hosts_btn)

        self._disconnect_btn = QPushButton()
        self._disconnect_btn.setFixedSize(28, 28)
        self._disconnect_btn.setIconSize(QSize(16, 16))
        self._disconnect_btn.setToolTip(t("remote.disconnect"))
        self._disconnect_btn.clicked.connect(self._disconnect)
        self._disconnect_btn.hide()
        h_layout.addWidget(self._disconnect_btn)

        root.addWidget(self._header)

        # 两个状态：主机列表 / 文件树
        self._stack = QStackedWidget()

        # --- 主机列表页 ---
        self._hosts_page = QWidget()
        hp_layout = QVBoxLayout(self._hosts_page)
        hp_layout.setContentsMargins(0, 0, 0, 0)
        hp_layout.setSpacing(0)

        self._empty_hint = QLabel(t("remote.no_hosts"))
        self._empty_hint.setWordWrap(True)
        self._empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_hint.setContentsMargins(20, 20, 20, 10)
        self._empty_hint.setStyleSheet("color: #888;")
        self._empty_hint.hide()
        hp_layout.addWidget(self._empty_hint)

        self._hosts_list = _HostListWidget()
        # 原地重命名别名（Enter/F2）：编辑框只改 alias，提交后走 _apply_host_rename
        self._hosts_list.setItemDelegate(_HostAliasDelegate(self))
        self._hosts_list.itemDoubleClicked.connect(self._on_host_activated)
        self._hosts_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._hosts_list.customContextMenuRequested.connect(self._on_hosts_context_menu)
        # 手动排序模式下允许拖拽改顺序；拖完把新顺序持久化。
        # InternalMove 由 _populate_hosts_list 按当前模式启停。
        self._hosts_list.setDragDropMode(QAbstractItemView.DragDropMode.NoDragDrop)
        self._hosts_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._hosts_list.rows_reordered.connect(self._on_hosts_reordered)
        hp_layout.addWidget(self._hosts_list, 1)

        self._stack.addWidget(self._hosts_page)

        # --- 文件树页 ---
        self._tree_page = QWidget()
        tp_layout = QVBoxLayout(self._tree_page)
        tp_layout.setContentsMargins(0, 0, 0, 0)
        tp_layout.setSpacing(0)

        # 路径栏 + 操作按钮
        self._path_bar = QFrame()
        self._path_bar.setFixedHeight(32)
        pb_layout = QHBoxLayout(self._path_bar)
        pb_layout.setContentsMargins(6, 2, 6, 2)
        pb_layout.setSpacing(2)

        # 四个统一风格的矢量线条图标按钮（图标在 _apply_theme 里按主题色绘制）
        self._up_btn = QPushButton()
        self._up_btn.setFixedSize(26, 26)
        self._up_btn.setIconSize(QSize(17, 17))
        self._up_btn.setToolTip(t("remote.up"))
        self._up_btn.clicked.connect(self._on_up)
        pb_layout.addWidget(self._up_btn)

        self._home_btn = QPushButton()
        self._home_btn.setFixedSize(26, 26)
        self._home_btn.setIconSize(QSize(17, 17))
        self._home_btn.setToolTip(t("remote.go_home"))
        self._home_btn.clicked.connect(self._on_home)
        pb_layout.addWidget(self._home_btn)

        self._refresh_btn = QPushButton()
        self._refresh_btn.setFixedSize(26, 26)
        self._refresh_btn.setIconSize(QSize(16, 16))
        self._refresh_btn.setToolTip(t("remote.refresh"))
        self._refresh_btn.clicked.connect(self._on_refresh)
        pb_layout.addWidget(self._refresh_btn)

        # 书签按钮：弹出菜单管理 / 跳转到已保存的远端路径（图标随收藏状态切换实/空心）
        self._bookmark_btn = QPushButton()
        self._bookmark_btn.setFixedSize(26, 26)
        self._bookmark_btn.setIconSize(QSize(16, 16))
        self._bookmark_btn.setToolTip(t("remote.bookmarks_tooltip"))
        self._bookmark_btn.clicked.connect(self._show_bookmark_menu)
        pb_layout.addWidget(self._bookmark_btn)

        # 路径显示与本地 Explorer 同款：面包屑（当前目录亮色、上级可点、宽度不够
        # 从左折叠），双击换成可编辑的路径框。远端永远是 POSIX 路径，切分用 posixpath。
        self.breadcrumb = _BreadcrumbBar(path_module=posixpath)
        self.breadcrumb.path_selected.connect(self._navigate_to_path)
        self.breadcrumb.edit_requested.connect(self._begin_path_edit)
        self.breadcrumb.segment_context_requested.connect(self._show_path_segment_menu)
        pb_layout.addWidget(self.breadcrumb, 1)

        self._path_edit = QLineEdit()
        self._path_edit.returnPressed.connect(self._on_path_edited)
        # 在默认的编辑右键菜单（撤销/复制/粘贴等）之上补一个「在此打开终端」
        self._path_edit.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._path_edit.customContextMenuRequested.connect(self._on_path_edit_context_menu)
        self._path_edit.installEventFilter(self)   # Esc = 放弃编辑
        self._path_edit.hide()                      # 默认显示面包屑
        pb_layout.addWidget(self._path_edit, 1)

        # 可选的端口转发入口放在齿轮旁，与左侧的路径导航按钮分开。
        self._forward_btn = QPushButton("🔀")
        self._forward_btn.setFixedSize(26, 26)
        self._forward_btn.setToolTip(t("remote.fwd_menu"))
        self._forward_btn.setAccessibleName(t("remote.fwd_menu"))
        self._forward_btn.clicked.connect(self._open_toolbar_forwards)
        pb_layout.addWidget(self._forward_btn)
        self._sync_forward_toolbar()
        self._settings_btn = QPushButton()
        self._settings_btn.setFixedSize(26, 26)
        self._settings_btn.setIconSize(QSize(16, 16))
        self._settings_btn.setToolTip(t("remote.settings_tooltip"))
        self._settings_btn.clicked.connect(self._show_settings_menu)
        pb_layout.addWidget(self._settings_btn)

        tp_layout.addWidget(self._path_bar)

        # 搜索框：多关键词（空格分隔）递归搜索当前目录下的远程文件/文件夹
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText(t("search.placeholder"))
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._on_search_text_changed)
        tp_layout.addWidget(self._search_edit)

        self._tree = _RemoteTreeWidget(self)
        self._tree.setHeaderHidden(True)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._on_context_menu)
        self._tree.itemExpanded.connect(self._on_item_expanded)
        self._tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        # 原地重命名由 panel 异步走 SFTP rename。
        self._tree.setItemDelegate(_RemoteItemDelegate(self, self._tree))
        tp_layout.addWidget(self._tree, 1)

        # 搜索结果列表（扁平展示命中项；默认隐藏，搜索时替换 _tree）
        self._search_results = explorer_common.ExplorerSearchResults()
        self.file_lists = (self._hosts_list, self._tree, self._search_results)
        self._search_results.folder_requested.connect(self._new_folder_from_result)
        self._search_results.setUniformItemSizes(True)
        self._search_results.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._search_results.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._search_results.customContextMenuRequested.connect(self._on_search_context_menu)
        self._search_results.setVisible(False)
        self._search_results.open_requested.connect(self._open_search_result)
        tp_layout.addWidget(self._search_results, 1)
        self._download_status = _DownloadStatus(self)
        tp_layout.addWidget(self._download_status)
        self._save_directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)

        # Keep the search input's native text clipboard shortcuts independent.
        for view in (self._tree, self._search_results):
            copy_sc = QShortcut(QKeySequence.StandardKey.Copy, view)
            copy_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            copy_sc.activated.connect(lambda: self._clipboard_copy_selection(None))
            paste_sc = QShortcut(QKeySequence.StandardKey.Paste, view)
            paste_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            paste_sc.activated.connect(self._paste_via_shortcut)

        self._stack.addWidget(self._tree_page)

        root.addWidget(self._stack, 1)

        # Cmd+R（macOS）/ Ctrl+R（其它平台）刷新当前视图：
        # 文件树页 → 刷新目录；主机列表页 → 重新读取主机。
        refresh_sc = QShortcut(QKeySequence("Ctrl+R"), self)
        refresh_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        refresh_sc.activated.connect(self._on_refresh_shortcut)

    def _on_refresh_shortcut(self):
        """Cmd+R：按当前所在页刷新——文件树刷新目录，主机列表重新读取主机。"""
        if self._stack.currentWidget() is self._tree_page and self._session is not None:
            self._on_refresh()
        else:
            self._reload_hosts()

    def _apply_theme(self):
        bg_dark = self.theme.get('bg_dark', '#1a1a2e')
        bg_medium = self.theme.get('bg_medium', '#16213e')
        bg_hover = self.theme.get('bg_hover', '#2a2a44')
        text = self.theme.get('text', '#eaeaea')
        text_dim = self.theme.get('text_dim', '#888888')
        if getattr(self, 'breadcrumb', None) is not None:
            self.breadcrumb.set_colors(text, text_dim)
        border = self.theme.get('border', '#3d3d5c')
        accent = self.theme.get('accent', '#667eea')
        selection_bg = self.theme.get('file_list_selection', accent)

        self.setStyleSheet(f"""
            QWidget {{ background-color: {bg_dark}; color: {text}; }}
        """)
        self._header.setStyleSheet(f"""
            QFrame {{ background-color: {bg_medium}; border-bottom: 1px solid {border}; }}
            QLabel {{ color: {text}; }}
            QPushButton {{
                background-color: transparent;
                border: 1px solid transparent; border-radius: 5px;
            }}
            QPushButton:hover {{ background-color: {bg_hover}; }}
            QPushButton:pressed {{ background-color: {border}; }}
        """)
        # 用主题前景色重绘头部三个线条图标，保证大小/粗细/对齐统一
        self._icon_color = text  # 书签按钮按收藏状态切换图标时复用
        self._reload_btn.setIcon(_make_git_tool_icon('refresh', text))
        self._add_btn.setIcon(_make_git_tool_icon('plus', text))
        self._hosts_btn.setIcon(_make_git_tool_icon('list', text))
        self._disconnect_btn.setIcon(_make_git_tool_icon('close', text))

        # 文件树页的导航工具栏：同一套矢量图标 + 一致的悬停样式
        self._path_bar.setStyleSheet(f"""
            QFrame {{ background-color: {bg_medium}; border-bottom: 1px solid {border}; }}
            QPushButton {{
                background-color: transparent;
                border: 1px solid transparent; border-radius: 5px;
            }}
            QPushButton:hover {{ background-color: {bg_hover}; }}
            QPushButton:pressed {{ background-color: {border}; }}
        """)
        self._up_btn.setIcon(_make_git_tool_icon('up', text, self._up_btn.iconSize().width()))
        self._home_btn.setIcon(_make_git_tool_icon('home', text, self._home_btn.iconSize().width()))
        self._refresh_btn.setIcon(_make_git_tool_icon('refresh', text))
        self._settings_btn.setIcon(_make_git_tool_icon('gear', text))
        self._update_bookmark_btn_state()  # 按当前收藏状态画 ★/☆
        list_tree_css = f"""
            QListWidget, QTreeWidget {{
                background-color: {bg_dark}; color: {text};
                border: none; outline: none;
            }}
            QListWidget::item, QTreeWidget::item {{
                padding: 4px 6px;
            }}
            QListWidget::item:selected, QTreeWidget::item:selected {{
                background-color: {selection_bg}; color: white;
            }}
            QListWidget::item:hover:!selected, QTreeWidget::item:hover:!selected {{
                background-color: {bg_hover};
            }}
            /* 原地重命名编辑框：显式配色和边距，避免文本被裁切 */
            QTreeWidget QLineEdit {{
                background-color: {bg_dark};
                color: {text};
                border: 1px solid {accent};
                padding: 0 4px;
                margin: 0;
                min-height: 18px;
                selection-background-color: {accent};
                selection-color: white;
            }}
        """
        explorer_common.style_file_list(self._hosts_list, theme_css=list_tree_css)
        self._tree.set_mark_colors(bg_dark, text, text_dim, border)
        explorer_common.style_file_list(self._tree, theme_css=list_tree_css + """
            QTreeWidget { padding-left: 15px; }
            QTreeWidget::item { padding: 4px 0; }
        """)
        self._path_edit.setStyleSheet(f"""
            QLineEdit {{
                background-color: {bg_medium}; color: {text};
                border: 1px solid {border}; border-radius: 3px;
                padding: 2px 6px;
            }}
            QLineEdit:focus {{ border: 1px solid {accent}; }}
        """)

        self._search_edit.setStyleSheet(f"""
            QLineEdit {{
                background-color: {bg_medium}; color: {text};
                border: 1px solid {border}; border-radius: 4px;
                padding: 4px 8px; margin: 4px;
            }}
            QLineEdit:focus {{ border: 1px solid {accent}; }}
        """)

        explorer_common.style_file_list(self._search_results, theme_css=f"""
            QListWidget {{
                background-color: {bg_dark}; color: {text};
                border: none; outline: none;
            }}
            QListWidget::item {{ padding: 4px 8px; }}
            QListWidget::item:hover {{ background-color: {bg_hover}; }}
            QListWidget::item:selected {{ background-color: {selection_bg}; color: white; }}
            QScrollBar:vertical {{
                background-color: {bg_dark}; width: 10px; border: none;
            }}
            QScrollBar::handle:vertical {{
                background-color: {border}; border-radius: 5px; min-height: 20px;
            }}
            QScrollBar::handle:vertical:hover {{ background-color: {text_dim}; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
        """)

    def apply_theme(self, theme: dict):
        self.theme = theme or {}
        self._apply_theme()

    def apply_language(self):
        self._download_status.apply_language()
        self._transfer_chip.setText(t("transfer.reopen"))
        self._transfer_chip.setToolTip(t("transfer.reopen_tooltip"))
        self._title_label.setText(t("remote.title"))
        self._reload_btn.setToolTip(t("remote.refresh_hosts"))
        self._add_btn.setToolTip(t("remote.add_host"))
        self._sync_view_tooltip()
        self._disconnect_btn.setToolTip(t("remote.disconnect"))
        self._up_btn.setToolTip(t("remote.up"))
        self._home_btn.setToolTip(t("remote.go_home"))
        self._refresh_btn.setToolTip(t("remote.refresh"))
        self._bookmark_btn.setToolTip(t("remote.bookmarks_tooltip"))
        self._settings_btn.setToolTip(t("remote.settings_tooltip"))
        self._search_edit.setPlaceholderText(t("search.placeholder"))
        self._forward_btn.setToolTip(t("remote.fwd_menu"))
        self._forward_btn.setAccessibleName(t("remote.fwd_menu"))
        self._empty_hint.setText(t("remote.no_hosts"))
        # 重建主机列表（条目文本本身是别名+真实地址，不用国际化）
        if self._session is None:
            self._populate_hosts_list()

    # ---------- 主机列表逻辑 ----------

    def _reload_hosts(self):
        self._hosts = parse_ssh_config()
        self._populate_hosts_list()

    def _populate_hosts_list(self):
        # 仅 manual 模式开启内部拖拽；切换前先按当前模式设好拖拽策略
        manual = (self._host_sort == 'manual')
        self._hosts_list.setDragDropMode(
            QAbstractItemView.DragDropMode.InternalMove if manual
            else QAbstractItemView.DragDropMode.NoDragDrop)
        # 重建列表会丢选中项：记住当前选中的主机，重建后再选回来（转发框
        # 关闭后的刷新等场景下用户正停在那一行）
        cur = self._hosts_list.currentItem()
        cur_alias = cur.data(_ROLE_ENTRY).alias if cur and cur.data(_ROLE_ENTRY) else None
        self._hosts_list.clear()
        combined = list(self._hosts) + list(self._extra_hosts)
        if not combined:
            self._empty_hint.show()
        else:
            self._empty_hint.hide()
            # 一次读出 MFA 主机集合（逐台读配置太亏），🔑 标出"这台要动态码"
            mfa_hosts = self._load_mfa_hosts()
            for h in self._sorted_hosts(combined):
                target = f"{h.user + '@' if h.user else ''}{h.hostname}:{h.port}"
                icon = "🔑" if h.alias in mfa_hosts else "🖥"
                text = f"{icon}  {h.alias}    {target}"
                item = QListWidgetItem(text)
                item.setData(_ROLE_ENTRY, h)
                item.setData(_ROLE_HOST_BASE_LABEL, text)
                self._set_forward_badge(item, self._active_forward_specs(h))
                # 允许 Enter/F2 原地重命名（编辑框由 _HostAliasDelegate 只显示 alias）
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
                self._hosts_list.addItem(item)
                if h.alias == cur_alias:
                    self._hosts_list.setCurrentItem(item)

    def _active_forward_specs(self, host: HostConfig) -> list:
        """这台主机上当前生效的转发规则（供列表标记/提示用）。

        转发挂在主连接上：主连接的 control socket 没了（空闲断开、外部
        `ssh -O exit`、进程重启后的陈旧登记），转发必然也没了——顺手把
        登记清掉，列表不会顶着一个假的 🔀。
        """
        if independent_forward.is_supported():
            return [spec for spec, state in independent_forward.tunnels.rules(host) if state == 'running']
        keys = self._active_forwards.get(host.alias)
        if not keys:
            return []
        if not ssh_control.master_socket_exists(host):
            self._forget_forwards(host.alias)
            return []
        rule_key = _ForwardsDialog.rule_key
        specs = [s for s in self._load_forwards(host.alias) if rule_key(s) in keys]
        # 对话框还没关闭时，新规则可能尚未写盘；完整身份里已有全部端点。
        known = {rule_key(s) for s in specs}
        for key in sorted(keys - known):
            kind, sep, endpoints = key.partition('|')
            fields = re.findall(r'\[[^]]+\]|[^:]+', endpoints)
            if not sep or kind not in ('-L', '-R', '-D') or len(fields) != (2 if kind == '-D' else 4):
                continue
            spec = dict(type=kind[1:], bind_host=fields[0], bind_port=fields[1])
            if kind != '-D':
                spec.update(dest_host=fields[2], dest_port=fields[3])
            specs.append(spec)
        return specs

    @staticmethod
    def _set_forward_badge(item, specs):
        base = item.data(_ROLE_HOST_BASE_LABEL)
        badge = f"🔀 {len(specs)}" if specs else ""
        item.setData(_ROLE_FORWARD_BADGE, badge)
        item.setText(f"{base}    {badge}" if badge else base)
        item.setToolTip(t("remote.fwd_active_tip", n=len(specs)) + "\n"
                        + "\n".join(ssh_control.forward_label(spec) for spec in specs)
                        if specs else "")

    def _refresh_independent_badges(self):
        for index in range(self._hosts_list.count()):
            item = self._hosts_list.item(index)
            self._set_forward_badge(item, self._active_forward_specs(item.data(_ROLE_ENTRY)))

    def _update_active_forwards(self, host, added, removed=()):
        if independent_forward.is_supported():
            self._broadcast_forward_badge(host.alias, self._active_forward_specs(host))
            return
        before = self._active_forwards.get(host.alias, set())
        after = (before - set(removed)).union(added)
        if before == after:
            return
        if after:
            self._active_forwards[host.alias] = after
        else:
            self._active_forwards.pop(host.alias, None)
        self._broadcast_forward_badge(host.alias, self._active_forward_specs(host))

    def _broadcast_forward_badge(self, alias, specs):
        for panel in tuple(_FORWARD_PANELS):
            if sip.isdeleted(panel) or panel._active_forwards is not self._active_forwards:
                continue
            for index in range(panel._hosts_list.count()):
                item = panel._hosts_list.item(index)
                if item.data(_ROLE_ENTRY).alias == alias:
                    panel._set_forward_badge(item, specs)

    def _forget_forwards(self, alias: str):
        """主连接被关掉 → 它上面的转发全没了，清登记并刷新列表标记。"""
        if self._active_forwards.pop(alias, None) is not None:
            self._broadcast_forward_badge(alias, [])

    def _on_add_host_clicked(self):
        dlg = _AddHostDialog(self, with_alias=True)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        text = dlg.value()
        if not text:
            return
        alias = dlg.alias()
        # 解析 [user@]host[:port]
        user = ""
        port = 22
        rest = text
        if "@" in rest:
            user, rest = rest.split("@", 1)
        if ":" in rest:
            host, port_s = rest.rsplit(":", 1)
            try:
                port = int(port_s)
            except ValueError:
                QMessageBox.warning(self, t("remote.add_host_title"), "Invalid port")
                return
        else:
            host = rest
        host = host.strip()
        if not host:
            return
        user = user.strip()
        # 持久化到 ~/.ssh/config，使其成为系统记录、重启后仍在
        # alias 留空时后端按主机名生成（并自动避让重名）
        try:
            append_ssh_config_host(hostname=host, user=user, port=port,
                                   alias=alias or None)
            self._reload_hosts()  # 从 config 重新读取，新主机会出现在列表里
        except Exception as e:
            # 写盘失败（权限等）→ 退回到仅本会话内存，避免直接丢失
            QMessageBox.warning(
                self, t("remote.add_host_title"),
                t("remote.add_host_save_failed").format(error=e),
            )
            cfg = HostConfig(alias=(alias or text), hostname=host,
                             user=user, port=port)
            self._extra_hosts.append(cfg)
            self._populate_hosts_list()

    def _on_host_activated(self, item: QListWidgetItem):
        host: HostConfig = item.data(_ROLE_ENTRY)
        if not host:
            return
        self._connect_to(host)

    def set_view_action(self, action):
        self._view_action = action
        action.changed.connect(self._sync_view_tooltip)
        self._sync_view_tooltip()

    def _sync_view_tooltip(self):
        action = getattr(self, '_view_action', None)
        shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText) if action else ""
        label = t("shortcuts.act.switch_remote_view")
        self._hosts_btn.setToolTip(f"{label} ({shortcut})" if shortcut else label)

    def focus_current_view(self):
        if self._stack.currentWidget() is self._hosts_page:
            view = self._hosts_list
        elif self._search_results.isVisibleTo(self._tree_page):
            view = self._search_results
        else:
            view = self._tree
        view.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _toggle_hosts_view(self):
        """连接状态下，在「文件树」与「主机列表」间切换。

        切到主机列表后可双击/右键连接其它主机（_connect_to 会先断开当前会话再连），
        从而在不关闭已打开的 SSH 终端 tab 的情况下开启新的远程连接。
        """
        if self._session is None:
            return
        if self._stack.currentWidget() is self._tree_page:
            self._stack.setCurrentWidget(self._hosts_page)
            self._reload_btn.show()   # 主机列表态：可刷新 / 新增主机
            self._add_btn.show()
        else:
            self._show_tree_view()

    def _show_tree_view(self):
        """回到当前会话的文件树页，并恢复对应的头部按钮可见性。"""
        self._stack.setCurrentWidget(self._tree_page)
        self._reload_btn.hide()
        self._add_btn.hide()

    def _add_recovery_menu(self, menu, host):
        from ssh_recovery import preferences, save_preferences
        options = menu.addMenu(t('recovery.menu'))
        if self._is_mfa_host(host.alias):
            options.addAction(t('recovery.mfa')).setEnabled(False)
            return
        auto, tmux = preferences(host)
        reconnect = options.addAction(t('recovery.auto'))
        persist = options.addAction(t('recovery.tmux'))

        def save():
            if not save_preferences(host, reconnect.isChecked(), persist.isChecked()):
                QMessageBox.warning(self, t('recovery.menu'), t('status.config_save_failed'))

        for action, checked in ((reconnect, auto), (persist, tmux)):
            action.setCheckable(True)
            action.setChecked(checked)
            action.triggered.connect(save)

    def _on_hosts_context_menu(self, pos):
        """主机列表右键菜单：连接 / 重命名 / 排序方式。

        右键空白处也能弹（仅排序子菜单），方便没有主机或想改排序时用。
        """
        item = self._hosts_list.itemAt(pos)
        host: HostConfig = item.data(_ROLE_ENTRY) if item is not None else None
        bg_medium = self.theme.get('bg_medium', '#16213e')
        text = self.theme.get('text', '#eaeaea')
        border = self.theme.get('border', '#3d3d5c')
        accent = self.theme.get('accent', '#667eea')
        menu_css = f"""
            QMenu {{
                background-color: {bg_medium}; color: {text};
                border: 1px solid {border}; border-radius: 4px; padding: 4px;
            }}
            QMenu::item {{ padding: 6px 20px; border-radius: 3px; }}
            QMenu::item:selected {{ background-color: {accent}; }}
            QMenu::separator {{ height: 1px; background-color: {border}; margin: 4px 10px; }}
        """
        menu = QMenu(self)
        menu.setStyleSheet(menu_css)
        # 「添加主机」始终可用（点空白处或点主机都在，方便随时新增）
        add_act = menu.addAction(t("remote.add_host_menu"))
        add_act.triggered.connect(lambda checked=False: self._on_add_host_clicked())
        menu.addSeparator()
        fwd_act = None
        if host is not None:
            connect_act = menu.addAction(t("remote.connect"))
            connect_act.triggered.connect(lambda checked=False, h=host: self._connect_to(h))
            self._add_recovery_menu(menu, host)
            # MFA 登录：先收动态码再连，之后所有文件操作复用这条主连接
            mfa_act = menu.addAction(t("remote.mfa_login_menu"))
            mfa_act.triggered.connect(lambda checked=False, h=host: self._mfa_login(h))
            if ssh_control.is_supported() or independent_forward.is_supported():
                fwd_act = menu.addAction(t("remote.fwd_menu"))
            if self._is_mfa_host(host.alias):
                if (ssh_control.is_supported()
                        and ssh_control.master_socket_exists(host)):
                    drop_act = menu.addAction(t("remote.mfa_drop_master"))
                    drop_act.triggered.connect(
                        lambda checked=False, h=host: self._drop_master(h))
                forget_act = menu.addAction(t("remote.mfa_forget"))
                forget_act.triggered.connect(
                    lambda checked=False, h=host: self._set_mfa_host(h.alias, None))
            new_win_act = menu.addAction(t("remote.connect_in_new_window"))
            new_win_act.triggered.connect(lambda checked=False, h=host: self.open_in_new_window.emit(h))
            menu.addSeparator()
            if ssh_keychain.available:
                forget_password = menu.addAction(t("remote.keychain_forget"))
                forget_password.triggered.connect(lambda checked=False, h=host: self._forget_keychain_password(h))
            edit_act = menu.addAction(t("remote.edit_host"))
            edit_act.triggered.connect(lambda checked=False, h=host: self._edit_host(h))
            rename_act = menu.addAction(t("remote.rename_host"))
            rename_act.triggered.connect(lambda checked=False, h=host: self._rename_host(h))
            delete_act = menu.addAction(t("remote.delete_host"))
            delete_act.triggered.connect(lambda checked=False, h=host: self._delete_host(h))
            menu.addSeparator()

        sort_menu = menu.addMenu(t("remote.sort_by"))
        sort_menu.setStyleSheet(menu_css)
        for mode, label_key in (('manual', 'remote.sort_manual'),
                                ('alias', 'remote.sort_alias'),
                                ('host', 'remote.sort_host')):
            act = sort_menu.addAction(t(label_key))
            act.setCheckable(True)
            act.setChecked(self._host_sort == mode)
            act.triggered.connect(lambda checked=False, m=mode: self._set_host_sort(m))
        chosen = menu.exec(self._hosts_list.viewport().mapToGlobal(pos))
        menu.deleteLater()
        if fwd_act is not None and chosen is fwd_act:
            self._show_forwards_dialog(host)

    def _rename_host(self, host: HostConfig):
        """给主机起个好记的别名（rename），并写回 ~/.ssh/config。"""
        dlg = _AddHostDialog(
            self,
            title=t("remote.rename_host_title"),
            hint=t("remote.rename_host_hint"),
            placeholder=t("remote.rename_host_placeholder"),
            initial=host.alias,
            ok_label=t("remote.rename_host_ok"),
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._apply_host_rename(host, dlg.value())

    def _apply_host_rename(self, host: HostConfig, new_alias: str):
        """把某主机别名改为 new_alias 并落盘/刷新。供弹窗重命名与 Enter/F2 原地
        重命名共用。别名为空或未变则忽略；重名/写盘失败弹一次提示。"""
        new_alias = (new_alias or "").strip()
        if not new_alias or new_alias == host.alias:
            return
        if not self._can_change_forward_host(host):
            return
        before = copy.copy(host)
        if self._is_memory_host(host):
            host.alias = new_alias          # 仅内存中的主机（未落 config）→ 直接改
            self._populate_hosts_list()
            self._rename_keychain_item(before, host)
            return
        try:
            renamed = rename_ssh_config_host(host.alias, new_alias)
        except ValueError:
            QMessageBox.warning(
                self, t("remote.rename_host_title"),
                t("remote.rename_host_exists").format(alias=new_alias),
            )
            return
        except Exception as e:
            QMessageBox.warning(
                self, t("remote.rename_host_title"),
                t("remote.rename_host_failed").format(error=e),
            )
            return
        if renamed:
            self._reload_hosts()
            self._rename_keychain_item(before, next((h for h in self._hosts if h.alias == new_alias), None))
        else:
            host.alias = new_alias          # config 里没匹配到（内存态）→ 直接改
            self._populate_hosts_list()
            self._rename_keychain_item(before, host)

    def _rename_keychain_item(self, before, after):
        if after is not None:
            from ssh_recovery import move_preferences
            move_preferences(before, after)
        if ssh_keychain.available and after is not None:
            try:
                ssh_keychain.rename(before, after)
            except (ImportError, OSError):
                self.error_occurred.emit(t("remote.keychain_rename_failed"))

    def _is_memory_host(self, host: HostConfig) -> bool:
        """该主机是否只存在于本会话内存（写盘失败退回的 _extra_hosts）而非 ~/.ssh/config。"""
        return any(h is host for h in self._extra_hosts)

    def _can_change_forward_host(self, host):
        if not independent_forward.is_supported():
            return True
        with _INDEPENDENT_AUTO_LOCK:
            auto_pending = host.credential_key in _INDEPENDENT_AUTO_PENDING
        dialog = _FORWARD_DIALOGS.get(host.alias)
        if (auto_pending or independent_forward.tunnels.rules(host)
                or (dialog is not None and not sip.isdeleted(dialog))):
            QMessageBox.information(self, t('remote.fwd_menu'), t('remote.fwd_host_change'))
            return False
        return True

    def _edit_host(self, host: HostConfig):
        """编辑主机：可改 [user@]host[:port] 与别名。config 里的主机就地改写
        （保留 IdentityFile / ProxyJump 等其它设置），内存主机直接改字段。"""
        target = f"{host.user + '@' if host.user else ''}{host.hostname}:{host.port}"
        dlg = _AddHostDialog(
            self,
            title=t("remote.edit_host_title"),
            hint=t("remote.edit_host_hint"),
            initial=target,
            initial_alias=host.alias,
            ok_label=t("remote.edit_host_ok"),
            with_alias=True,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        text = dlg.value()
        if not text:
            return

        # 解析 [user@]host[:port]
        user, port, rest = "", 22, text
        if "@" in rest:
            user, rest = rest.split("@", 1)
        if ":" in rest:
            host_s, port_s = rest.rsplit(":", 1)
            try:
                port = int(port_s)
            except ValueError:
                QMessageBox.warning(self, t("remote.edit_host_title"), "Invalid port")
                return
        else:
            host_s = rest
        host_s = host_s.strip()
        if not host_s:
            return
        user = user.strip()
        new_alias = dlg.alias() or host.alias
        if not self._can_change_forward_host(host):
            return

        before = copy.copy(host)
        if self._is_memory_host(host):
            host.alias, host.hostname, host.user, host.port = new_alias, host_s, user, port
            self._populate_hosts_list()
            self._rename_keychain_item(before, host)
            return

        try:
            # 先改别名（若变了），再就地更新 HostName/User/Port
            if new_alias != host.alias:
                try:
                    rename_ssh_config_host(host.alias, new_alias)
                except ValueError:
                    QMessageBox.warning(
                        self, t("remote.edit_host_title"),
                        t("remote.rename_host_exists").format(alias=new_alias))
                    return
            update_ssh_config_host(new_alias, hostname=host_s, user=user, port=port)
            self._reload_hosts()
            self._rename_keychain_item(before, next((h for h in self._hosts if h.alias == new_alias), None))
        except Exception as e:
            QMessageBox.warning(
                self, t("remote.edit_host_title"),
                t("remote.edit_host_failed").format(error=e))

    def _delete_host(self, host: HostConfig):
        """从列表删除主机：config 主机从 ~/.ssh/config 移除，内存主机直接摘掉。"""
        resp = QMessageBox.question(
            self, t("remote.delete_host_title"),
            t("remote.delete_host_confirm").format(alias=host.alias),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
            action=t("remote.delete"), danger=True,
        )
        if resp != QMessageBox.StandardButton.Yes:
            return
        if not self._can_change_forward_host(host):
            return

        from ssh_recovery import move_preferences
        if self._is_memory_host(host):
            move_preferences(host)
            self._extra_hosts = [h for h in self._extra_hosts if h is not host]
            self._populate_hosts_list()
            return

        try:
            removed = remove_ssh_config_host(host.alias)
        except Exception as e:
            QMessageBox.warning(
                self, t("remote.delete_host_title"),
                t("remote.delete_host_failed").format(error=e))
            return
        move_preferences(host)
        if removed:
            self._reload_hosts()
        else:
            # config 里没找到（可能是内存态）→ 兜底也从内存列表摘掉
            self._extra_hosts = [h for h in self._extra_hosts if h is not host]
            self._populate_hosts_list()

    # ---------- 连接 ----------

    def _connect_to(self, host: HostConfig, *, mfa_answers: Optional[dict] = None):
        """连接主机。

        该主机被记过「需要动态码」而调用方又没带答案时，先弹 MFA 登录框把码收齐
        再连（_mfa_login 会带着 mfa_answers 回到这里），这样认证回调有现成答案可
        用，不必在认证中途弹框干等用户翻手机。
        """
        # The host editor can mutate its list entry while a session is running.
        host = copy.deepcopy(host)
        current = self._session
        if (mfa_answers is None and current is not None
                and current.host_config.credential_key == host.credential_key):
            if current is self._connecting_session or current is self._recovering_session:
                return
            if current.is_alive():
                self._show_tree_view()
                return
            if hasattr(current, 'recover_async'):
                self._auth_cancelled = False
                self._recovering_session = current
                self._subtitle_label.setText(t("remote.connecting", host=host.alias))
                future = current.recover_async()

                def finished(f):
                    if not sip.isdeleted(self):
                        error = f.exception()
                        self._recovery_finished.emit(current, str(error) if error else "")
                future.add_done_callback(finished)
                return
        if mfa_answers is None and self._is_mfa_host(host.alias):
            self._mfa_login(host)
            return
        restore_path = (self._current_path if current is not None
                        and current.host_config.credential_key == host.credential_key
                        and current is not self._connecting_session else None)
        if current is not None:
            self._disconnect(forget=False)
        self._restore_path = restore_path
        self._auth_cancelled = False
        self._pending_mfa = mfa_answers
        self._mfa_reuse_attempt = bool(mfa_answers and mfa_answers.get("reuse"))
        if mfa_answers is None:
            # 普通连接：恢复默认行为（连上即开 SSH 终端标签、不做空闲断开），
            # 免得上一次 MFA 登录的选择粘到别的主机上
            self._mfa_open_terminal = True
            self._mfa_keep_secs = 0
        self._subtitle_label.setText(t("remote.connecting", host=host.alias))
        self._add_btn.hide()
        self._reload_btn.hide()

        mfa = (mfa_answers is not None or self._is_mfa_host(host.alias))
        if mfa and ssh_control.is_supported():
            # 堡垒机（MFA/动态码）走系统 ssh 的常驻主连接：认证完全交给
            # OpenSSH ——它吃 ~/.ssh/config（ProxyJump/IdentityFile/别名），
            # 用户终端里能连上的这里就能连上；动态码只在建主连接时用一次，
            # 之后所有文件操作复用那条已认证连接，零交互。
            sess = ssh_control.ControlMasterSession(host, parent=self)
            sess.connected.connect(lambda: self._on_session_connected(sess))
            sess.connect_failed.connect(
                lambda msg: self._on_session_connect_failed(sess, msg))
            answers = mfa_answers or {}
            self._session = self._connecting_session = sess
            sess.connect_async(
                mfa_code=answers.get('code') or "",
                mfa_password=answers.get('password') or "",
                # 0 = 用户选了「不自动断开」→ ssh 那边也别设期限
                keep_hours=self._mfa_keep_secs // 3600,
            )
            # 码已经交给 ssh 了，面板这边不再留副本
            self._clear_pending_mfa()
            return

        sess = SSHSession(host, parent=self)
        sess.connected.connect(lambda: self._on_session_connected(sess))
        sess.connect_failed.connect(lambda msg: self._on_session_connect_failed(sess, msg))
        sess.host_key_check_degraded.connect(self._on_host_key_degraded)
        sess.use_keychain = ssh_keychain.available and not mfa
        if sess.use_keychain:
            sess.keychain_failed.connect(self.error_occurred.emit)
        password = self._cached_passwords.pop(host.credential_key, None)
        if password:
            sess.seed_verified_password(password)
        self._session = self._connecting_session = sess
        sess.connect_async(
            password_provider=lambda label: self._prompt_password(label, sess),
            passphrase_provider=lambda label: self._prompt_password(label, sess),
            interactive_provider=lambda alias, prompt, echo: self._prompt_interactive(
                alias, prompt, echo, sess),
            # 走 MFA 的主机：一把密钥都别试。堡垒机同时宣告 publickey，但只有
            # 交互认证能过，试密钥只会把 MaxAuthTries 打满被掐线
            # （"transport shut down or saw EOF"），码框都轮不到弹。
            prefer_interactive=mfa,
        )

    # ---------- MFA / 动态码登录 ----------

    def _mfa_login(self, host: HostConfig, *, allow_reuse: bool = True):
        """弹 MFA 登录框收动态码（+可选密码），然后带着答案去连。

        主连接还在（控制套接字存在）时直接复用，一个码都不用输 —— 这正是
        「常驻主连接」的意义。复用失败会回到这里再要一次码（allow_reuse=False）。
        取消 → 什么都不做（不留半连接状态）。
        """
        if (allow_reuse and ssh_control.is_supported()
                and ssh_control.master_socket_exists(host)):
            logger.info("[RemoteExplorerPanel] reusing existing ssh master for %s",
                        host.alias)
            self._mfa_reuse_attempt = True
            self._connect_to(host, mfa_answers={
                'alias': host.alias, 'code': None, 'code_used': True,
                'password': None, 'password_used': True, 'reuse': True,
            })
            return
        dlg = _MfaLoginDialog(
            self, alias=host.alias,
            keep_secs=self._get_mfa_keep(host.alias),
            # 有主连接可复用时，终端标签不用再输码 → 默认帮用户勾上
            terminal_default=ssh_control.is_supported(),
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._mfa_reuse_attempt = False
        code = dlg.code()
        password = dlg.password()
        self._mfa_keep_secs = dlg.keep_secs()
        self._mfa_open_terminal = dlg.open_terminal()
        # 预收答案只交给这一轮认证。
        answers = {
            'alias': host.alias,
            'code': code or None,
            'code_used': False,
            'password': password or None,
            'password_used': False,
        }
        # 记住这台主机走 MFA（含本次选的保持时长），下次连接直接弹这个框
        self._set_mfa_host(host.alias, self._mfa_keep_secs)
        self._touch_activity()
        self._connect_to(host, mfa_answers=answers)

    def _take_pre_answer(self, alias: str, prompt: str) -> Optional[str]:
        """从 MFA 登录框预收的答案里取一条来回答服务器的提示（没有则 None）。

        规则：密码类提示吃密码、其它（动态码/验证码）吃动态码；两者都只自动作答
        一次——服务器再问同一类，说明刚才那个被拒了或还要第二个码，此时必须回到
        弹框问用户，否则会拿同一个错答案把 MaxAuthTries 打满。
        """
        with self._mfa_lock:
            bundle = self._pending_mfa
            if not bundle or bundle.get('alias') != alias:
                return None
            if looks_like_password_prompt(prompt):
                if bundle.get('password') and not bundle.get('password_used'):
                    bundle['password_used'] = True
                    return bundle['password']
                return None
            if bundle.get('code') and not bundle.get('code_used'):
                bundle['code_used'] = True
                code = bundle['code']
                bundle['code'] = None      # 一次性：用完立刻从内存里抹掉
                return code
            return None

    def _clear_pending_mfa(self):
        """认证结束（成功/失败/断开）后擦掉预收答案。"""
        with self._mfa_lock:
            self._pending_mfa = None

    # ---- 「该主机需要动态码」标记（按别名持久化；只存标记与保持时长）----

    CONFIG_KEY_MFA_HOSTS = 'remote_explorer_mfa_hosts'

    def _load_mfa_hosts(self) -> dict:
        hosts = app_config.read_config().get(self.CONFIG_KEY_MFA_HOSTS)
        return dict(hosts) if isinstance(hosts, dict) else {}

    def _is_mfa_host(self, alias: str) -> bool:
        return bool(alias) and alias in self._load_mfa_hosts()

    def _get_mfa_keep(self, alias: str) -> Optional[int]:
        """该主机上次选的主连接保持时长（秒）；没记过返回 None（用默认值）。"""
        rec = self._load_mfa_hosts().get(alias)
        if isinstance(rec, dict):
            val = rec.get('keep')
            if isinstance(val, int) and val >= 0:
                return val
        return None

    def _set_mfa_host(self, alias: str, keep_secs: Optional[int]):
        """记住/清除「这台主机用 MFA 登录」。keep_secs=None 表示取消标记。"""
        if not alias:
            return

        def _apply(cfg):
            hosts = cfg.get(self.CONFIG_KEY_MFA_HOSTS)
            if not isinstance(hosts, dict):
                hosts = {}
            if keep_secs is None:
                hosts.pop(alias, None)
            else:
                hosts[alias] = {'keep': int(keep_secs)}
            cfg[self.CONFIG_KEY_MFA_HOSTS] = hosts

        app_config.update_config_with(_apply, description='remote-mfa-hosts')
        self._populate_hosts_list()   # 🔑 标记立刻反映到列表上

    # ---- 端口转发（挂在 ssh 主连接上，按主机持久化） ----

    CONFIG_KEY_FORWARDS = 'remote_explorer_forwards'
    CONFIG_KEY_FORWARD_GROUPS = 'remote_explorer_forward_groups'

    def _load_forwards(self, alias: str) -> list:
        data = app_config.read_config().get(self.CONFIG_KEY_FORWARDS)
        rules = data.get(alias) if isinstance(data, dict) else None
        return [dict(r) for r in rules if isinstance(r, dict)] if isinstance(rules, list) else []

    def _load_forward_groups(self, alias: str):
        data = app_config.read_config().get(self.CONFIG_KEY_FORWARD_GROUPS, {})
        state = data.get(alias, {}) if isinstance(data, dict) else {}
        if not isinstance(state, dict):
            return {}, ""
        groups = state.get("groups", {})
        if not isinstance(groups, dict):
            groups = {}
        selected = state.get("selected", "")
        return groups, selected if isinstance(selected, str) else ""

    def _save_forwards(self, alias: str, rules: list, groups=None, selected_group=""):
        if not alias:
            return

        def _apply(cfg):
            data = cfg.get(self.CONFIG_KEY_FORWARDS)
            if not isinstance(data, dict):
                data = {}
            if rules:
                data[alias] = [dict(r) for r in rules]
            else:
                data.pop(alias, None)
            cfg[self.CONFIG_KEY_FORWARDS] = data
            if groups is not None:
                states = cfg.get(self.CONFIG_KEY_FORWARD_GROUPS)
                states = dict(states) if isinstance(states, dict) else {}
                states[alias] = {"groups": groups, "selected": selected_group}
                cfg[self.CONFIG_KEY_FORWARD_GROUPS] = states

        return app_config.update_config_with(_apply, description='remote-forwards')

    def _run_blocking(self, fn, label: str, *, inline=False):
        """Run work off the GUI thread and keep processing Qt events while waiting."""
        fut = ThreadPoolExecutor(max_workers=1).submit(fn)
        if fut.done():
            return fut.result()
        dlg = None
        status = None
        status_timer = None
        status_shown = False
        if inline:
            status = self.window().findChild(QStatusBar)
            if status is not None:
                def show_status():
                    nonlocal status_shown
                    if not fut.done() and not sip.isdeleted(status):
                        status_shown = True
                        status.showMessage(label)

                # Brief connection checks should leave the status bar alone.
                status_timer = QTimer()
                status_timer.setSingleShot(True)
                status_timer.timeout.connect(show_status)
                status_timer.start(500)
        else:
            dlg = QProgressDialog(label, "", 0, 0, self)
            dlg.setCancelButton(None)
            dlg.setWindowModality(Qt.WindowModality.WindowModal)
            dlg.setMinimumDuration(300)
        loop = QEventLoop()
        fut.add_done_callback(lambda _future: QMetaObject.invokeMethod(
            loop, 'quit', Qt.ConnectionType.QueuedConnection))
        try:
            if not fut.done():
                loop.exec()
        finally:
            if dlg is not None and not sip.isdeleted(dlg):
                dlg.close()
                dlg.deleteLater()
            if status_timer is not None:
                status_timer.stop()
                if status_shown and not sip.isdeleted(status) and status.currentMessage() == label:
                    status.clearMessage()
        return fut.result()

    def _ensure_master_interactive(self, host: HostConfig) -> bool:
        """端口转发要挂在主连接上：没有就建一条。

        要动态码的堡垒机只能走「🔑 MFA 登录」（提示用户）。普通主机自己建：
        先试密钥 / agent，不行就用面板里缓存过的密码，再不行弹框要一次密码。
        """
        if ssh_control.master_socket_exists(host):
            pre_qos = self._run_blocking(
                lambda: ssh_control.master_is_pre_qos(host),
                t("remote.fwd_checking"), inline=True)
            if sip.isdeleted(self):
                return False
            if not pre_qos:
                return True
            if self._is_mfa_host(host.alias):
                # MFA 主连接不能静默重建（要重输动态码），但它挂着低优先级
                # DSCP、转发慢——问用户要不要现在重登换成交互档。
                if self._offer_mfa_qos_relogin(host):
                    return False   # 用户选了重登：断开重连流程接管，别再开转发框
                return True        # 用户不重登：照旧用（慢的）主连接
            self._refresh_pre_qos_master(host, pre_qos=pre_qos, inline=True)
            return True
        if self._is_mfa_host(host.alias):
            QMessageBox.information(self, t("remote.fwd_title", host=host.alias),
                                    t("remote.fwd_need_master"))
            return False
        password = self.get_cached_password(host) or ""
        for attempt in range(2):
            try:
                self._run_blocking(
                    lambda pw=password: ssh_control.ensure_master(host, password=pw),
                    t("remote.fwd_connecting_master", host=host.alias), inline=True)
                if sip.isdeleted(self):
                    return False
                if password:
                    self.prime_cached_password(host, password)
                return True
            except ssh_control.NeedsPassword:
                if sip.isdeleted(self):
                    return False
                if attempt == 1:
                    break
                pw, ok = QInputDialog.getText(
                    self, t("remote.password_title"),
                    t("remote.password_prompt", host=host.alias),
                    QLineEdit.EchoMode.Password)
                if not ok or not pw:
                    return False
                password = pw
            except Exception as e:      # noqa: BLE001 — 报给用户
                if not sip.isdeleted(self):
                    QMessageBox.warning(self, t("remote.fwd_title", host=host.alias),
                                        t("remote.fwd_master_failed", error=str(e)))
                return False
        QMessageBox.warning(self, t("remote.fwd_title", host=host.alias),
                            t("remote.fwd_master_failed", error=t("remote.fwd_auth_failed")))
        return False

    def _offer_mfa_qos_relogin(self, host: HostConfig) -> bool:
        """MFA 主连接挂着低优先级 DSCP（老版本 / ssh -G 瞬时失败留下的），转发慢。
        它不能静默重建，问用户要不要现在重登换成交互档。选「是」就断开主连接并
        重新走 MFA 登录，返回是否已发起重登。"""
        ret = QMessageBox.question(
            self, t("remote.fwd_title", host=host.alias),
            t("remote.fwd_mfa_qos_relogin"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
            action=t("remote.reconnect"))
        if ret != QMessageBox.StandardButton.Yes:
            return False
        self._drop_master(host)
        self._mfa_login(host, allow_reuse=False)
        return True

    def _refresh_pre_qos_master(self, host: HostConfig, *, pre_qos=None, inline=False) -> bool:
        """升级后还活着的老主连接（修复前建的，低优先级标记）→ 非 MFA 主机
        静默关掉重建，让挂上去的转发真正提速。MFA 主机重建要重输码，不动，
        用户「退出主连接」再登一次即可。返回是否已换成新主连接（本来就是
        新的也算 True）。"""
        if pre_qos is None:
            pre_qos = ssh_control.master_is_pre_qos(host)
        if not pre_qos:
            return True
        if self._is_mfa_host(host.alias):
            return False
        # 重建 = `-O exit` + 新建：搭在这条主连接上的终端标签（本窗口和别的
        # 窗口都算）会一起被掐断。有人搭车就不动，提示一次让用户自己挑时机。
        if inline:
            riders = self._run_blocking(
                lambda: ssh_control.master_riders(host),
                t("remote.fwd_checking"), inline=True)
            if sip.isdeleted(self):
                return False
        else:
            riders = ssh_control.master_riders(host)
        if riders:
            notified = getattr(self, '_pre_qos_notified', None)
            if notified is None:
                notified = self._pre_qos_notified = set()
            if host.alias not in notified:
                notified.add(host.alias)
                logger.info("[RemoteExplorerPanel] master for %s is pre-QoS but "
                            "%d terminal(s) ride on it; not rebuilding",
                            host.alias, len(riders))
                self.error_occurred.emit(t("remote.fwd_master_riders_skip",
                                           host=host.alias, n=len(riders)))
            return False
        try:
            password = self.get_cached_password(host) or ""
            self._run_blocking(
                lambda: ssh_control.refresh_master(host, password=password),
                t("remote.fwd_refreshing_master", host=host.alias), inline=inline)
        except Exception as e:      # noqa: BLE001 — 重建失败就保留旧的
            logger.info("[RemoteExplorerPanel] refresh master for %s failed: %s",
                        host.alias, e)
            return False
        # 老主连接上挂的转发随它一起没了：清登记，让用户/自动挂载重新挂
        if not sip.isdeleted(self):
            self._forget_forwards(host.alias)
        return True

    def _show_forwards_dialog(self, host: HostConfig):
        """端口转发管理框。规则挂在主连接上，所以先确保主连接在。"""
        if host.alias in _FORWARD_DIALOGS_OPENING:
            return
        existing = _FORWARD_DIALOGS.get(host.alias)
        if existing is not None and not sip.isdeleted(existing):
            # Other terminal windows remain usable while the editor is open.
            # Reuse its editor so two copies cannot overwrite the same rules.
            window = existing.window()
            window.raise_()
            window.activateWindow()
            existing._close_btn.setFocus()
            return
        _FORWARD_DIALOGS_OPENING.add(host.alias)
        try:
            self._open_forwards_dialog(host)
        finally:
            _FORWARD_DIALOGS_OPENING.discard(host.alias)

    def _open_forwards_dialog(self, host: HostConfig):
        supports_master = ssh_control.is_supported()
        independent = not supports_master and independent_forward.is_supported()
        if not independent and not supports_master:
            QMessageBox.information(self, t("remote.fwd_title", host=host.alias),
                                    t("remote.fwd_unsupported"))
            return
        session = self._session
        was_visible = self.isVisible()
        if not independent and not self._ensure_master_interactive(host):
            return
        if (sip.isdeleted(self) or self._session is not session
                or (was_visible and not self.isVisible())):
            return
        rules = self._load_forwards(host.alias)
        active = set(self._active_forwards.get(host.alias, ()))
        # 三个回调都走 _run_blocking：`ssh -O forward` 正常几十毫秒，但主连接
        # 卡住时要等到 15s 超时，不能把 GUI 线程一起冻住
        def _bg(fn):
            return lambda spec: self._run_blocking(
                lambda: fn(spec), t("remote.fwd_applying"))

        if independent:
            apply = independent_forward.tunnels.apply
            statuses = independent_forward.tunnels.statuses
            force = None
            live = independent_forward.tunnels.rules(host)
            saved_keys = {_ForwardsDialog.rule_key(spec) for spec in rules}
            rules.extend(spec for spec, _state in live if _ForwardsDialog.rule_key(spec) not in saved_keys)
            active = {_ForwardsDialog.rule_key(spec) for spec, state in live if state == 'running'}
        else:
            apply = ssh_control.forward_apply
            statuses = ssh_control.forward_statuses
            force = _bg(lambda spec: ssh_control.forward_force_apply(
                host, spec, mfa=self._is_mfa_host(host.alias),
                password=self.get_cached_password(host) or ""))

        # Populate the first frame with the current rule states using the
        # same inline progress as connection preparation.
        initial_status = ([], None)
        if rules:
            try:
                states = self._run_blocking(
                    lambda: statuses(host, rules), t('remote.fwd_checking'), inline=True)
                initial_status = (states, None)
            except Exception as exc:
                initial_status = (None, exc)
        if (sip.isdeleted(self) or self._session is not session
                or (was_visible and not self.isVisible())):
            return
        groups, selected_group = self._load_forward_groups(host.alias)
        owner = self.window()
        dlg = _ForwardsDialog(
            owner, alias=host.alias, rules=rules,
            groups=groups, selected_group=selected_group,
            save_cb=lambda rules, groups, selected: self._save_forwards(
                host.alias, rules, groups, selected),
            apply_cb=_bg(lambda spec: apply(host, spec, cancel=False)),
            cancel_cb=_bg(lambda spec: apply(host, spec, cancel=True)),
            force_cb=force, independent=independent,
            active=active, initial_status=initial_status,
            active_changed=lambda added, removed: self._update_active_forwards(host, added, removed),
            status_cb=lambda specs: statuses(host, specs),
            status_runner=lambda fn: self._run_blocking(fn, t('remote.fwd_checking')),
            probe_cb=lambda spec, target: self._probe_forward(host, spec, target, statuses, independent),
            discover_cb=lambda: self._discover_forward_ports(host, independent),
        )
        _FORWARD_DIALOGS[host.alias] = dlg
        if (not owner.isActiveWindow() and owner.isVisible() and not owner.isMinimized()
                and QApplication.activeWindow() is None
                and QApplication.applicationState() == Qt.ApplicationState.ApplicationActive):
            # A native popup can leave the app temporarily without a key
            # window. Restore the owner only if no other window took focus.
            owner.activateWindow()
        overlay = _ForwardDialogOverlay(owner, dlg)

        def finish(_result):
            _FORWARD_DIALOGS.pop(host.alias, None)
            try:
                if not sip.isdeleted(self):
                    self._save_forwards(host.alias, dlg.rules(), dlg.groups(), dlg.selected_group())
            finally:
                overlay.dismiss()

        dlg.finished.connect(finish)
        overlay.show()
        overlay.raise_()
        dlg._close_btn.setFocus()

    def _forward_inspector(self, host, independent):
        if not independent:
            return partial(forward_diagnostics.master_inspect, host)
        for panel in (self, *tuple(_FORWARD_PANELS)):
            if sip.isdeleted(panel):
                continue
            session = panel._session
            if (isinstance(session, SSHSession) and session.is_connected()
                    and session.host_config.credential_key == host.credential_key):
                return session.inspect

        def disconnected(_command, _timeout):
            raise RuntimeError(t('remote.fwd_discover_connect'))

        return disconnected

    def _discover_forward_ports(self, host, independent):
        inspect = self._forward_inspector(host, independent)
        return self._run_blocking(lambda: forward_diagnostics.discover_listeners(inspect),
                                  t('remote.fwd_discover'))

    def _probe_forward(self, host, spec, target, statuses, independent):
        inspect = self._forward_inspector(host, independent)
        return self._run_blocking(lambda: forward_diagnostics.check_forward(
            host, spec, target, statuses=statuses,
            remote_tcp=partial(forward_diagnostics._remote_tcp, inspect=inspect)),
            t('remote.fwd_probe_checking'))

    def _auto_apply_forwards(self, host: HostConfig):
        """连上之后自动挂勾了「自动」的转发；失败只提示，不影响连接。"""
        supports_master = ssh_control.is_supported()
        if not supports_master and independent_forward.is_supported():
            pending = [spec for spec in self._load_forwards(host.alias) if spec.get('auto')]
            if pending:
                self._start_independent_auto(host, pending)
            return
        if not supports_master:
            return
        if not ssh_control.master_socket_exists(host):
            # 主连接不在 → 之前登记的转发（上次会话留下的）必然已失效，
            # 不能拿它当「已挂」跳过自动挂载
            self._forget_forwards(host.alias)

        def _pending():
            applied = set(self._active_forwards.get(host.alias, ()))
            return [
                spec for spec in self._load_forwards(host.alias)
                if spec.get("auto") and _ForwardsDialog.rule_key(spec) not in applied]

        pending = _pending()
        if not pending:
            return
        if ssh_control.master_socket_exists(host):
            # 老主连接换新的（非 MFA）——只在真有转发要挂时才做：重建会掐断
            # 搭在主连接上的终端标签，没转发可挂就别碰它
            self._refresh_pre_qos_master(host)
            pending = _pending()   # 重建会清登记，原先已挂的也要重挂
        # 普通（非 MFA）主机连上时还没有主连接：用刚才连接用的密钥/密码悄悄
        # 建一条，建不起来就提示、不影响这次连接
        if (not ssh_control.master_socket_exists(host)
                and not self._is_mfa_host(host.alias)):
            try:
                self._run_blocking(
                    lambda: ssh_control.ensure_master(
                        host, password=self.get_cached_password(host) or ""),
                    t("remote.fwd_connecting_master", host=host.alias))
            except Exception as e:      # noqa: BLE001
                self.error_occurred.emit(t("remote.fwd_master_failed", error=str(e)))
                return
        ok, failed = self._run_blocking(lambda: self._apply_saved_forwards(
            host, pending, ssh_control.forward_statuses, ssh_control.forward_apply), t('remote.fwd_applying'))
        self._report_applied_forwards(host, ok, failed)

    def _start_independent_auto(self, host, pending):
        identity = host.credential_key
        with _INDEPENDENT_AUTO_LOCK:
            if identity in _INDEPENDENT_AUTO_PENDING:
                return
            _INDEPENDENT_AUTO_PENDING.add(identity)

        def start():
            try:
                ok, failed = self._apply_saved_forwards(host, pending, independent_forward.tunnels.statuses,
                                                        independent_forward.tunnels.apply)
                if not sip.isdeleted(self):
                    self._auto_forwards_finished.emit(host, ok, failed)
            finally:
                with _INDEPENDENT_AUTO_LOCK:
                    _INDEPENDENT_AUTO_PENDING.discard(identity)

        threading.Thread(target=start, name='ssh-auto-forwards', daemon=True).start()

    @staticmethod
    def _apply_saved_forwards(host, pending, statuses, apply):
        ok, failed = [], []
        states = statuses(host, pending)
        for spec, state in zip(pending, states):
            try:
                if state == 'invalid':
                    raise ValueError(ssh_control.forward_rule_error(spec))
                if state != 'running':
                    apply(host, spec, cancel=False)
                ok.append(_ForwardsDialog.rule_key(spec))
                logger.info('[RemoteExplorerPanel] port forward up: %s', ssh_control.forward_label(spec))
            except Exception as error:  # noqa: BLE001 — report each failed rule and continue
                failed.append((spec, str(error)))
        return ok, failed

    def _report_applied_forwards(self, host, ok, failed):
        self._update_active_forwards(host, ok)
        for spec, err in failed:
            self.error_occurred.emit(t(
                "remote.fwd_failed", rule=ssh_control.forward_label(spec), error=err))

    # ---- 主连接空闲保持 ----

    def _touch_activity(self):
        """记一次「用户还在用这条连接」。自动刷新轮询不算（否则永远不空闲）。"""
        self._last_activity = time.monotonic()

    @staticmethod
    def _shutdown_master(sess) -> bool:
        """关掉 ssh 常驻主连接（只有 ControlMaster 后端有这回事）。"""
        fn = getattr(sess, 'shutdown_master', None)
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception:
            logger.debug("shutdown_master failed", exc_info=True)
            return False

    def _drop_master(self, host: HostConfig):
        """右键「退出主连接」：断开并关掉主连接，下次要重新输动态码。"""
        if (self._session is not None
                and self._session.host_config.alias == host.alias):
            self._shutdown_master(self._session)
            self._disconnect()
            self._forget_forwards(host.alias)
            return
        ssh_control.master_exit(host)
        self._forget_forwards(host.alias)

    def _check_idle_timeout(self):
        """空闲看门狗：超过保持时长就断开主连接，提示需要重新 MFA 登录。"""
        if self._session is None or self._mfa_keep_secs <= 0:
            return
        if self._download_status.session is self._session and self._download_status.pending:
            return
        idle = time.monotonic() - self._last_activity
        if idle < self._mfa_keep_secs:
            return
        alias = self._session.host_config.alias
        logger.info("[RemoteExplorerPanel] MFA session idle %.0fs > %ds, "
                    "closing master connection to %s",
                    idle, self._mfa_keep_secs, alias)
        # ControlMaster 后端的 disconnect() 故意留着主连接（它是一个动态码换来
        # 的），所以空闲到期必须显式把它关掉，否则"保持时长"形同虚设
        self._shutdown_master(self._session)
        self._disconnect()
        self._forget_forwards(alias)
        self.error_occurred.emit(t(
            "remote.mfa_idle_disconnected", host=alias,
            minutes=max(1, self._mfa_keep_secs // 60)))

    _password_prompt_signal = pyqtSignal(object)
    _interactive_prompt_signal = pyqtSignal(object)
    _prompt_expired = pyqtSignal(object)
    _PROMPT_WAIT_SECS = INTERACTIVE_AUTH_TIMEOUT

    def _cancel_pending_prompts(self):
        with self._prompt_lock:
            request = getattr(self, '_auth_request', None)
            self._auth_request = None
            if request:
                request['done'].set()
        if request:
            self._dismiss_prompt(request)

    def _dismiss_prompt(self, request):
        dialog = request.get('dialog')
        if dialog is not None and not sip.isdeleted(dialog):
            dialog.reject()

    def _prompt_password(self, label, session=None):
        return self._request_auth(session, label, None, False)

    def _prompt_interactive(self, alias, prompt, echo, session=None):
        return self._request_auth(session, alias, prompt, echo)

    def _request_auth(self, session, alias, prompt, echo):
        with self._prompt_lock:
            if session is not None and session is not self._session:
                return None
            if prompt is not None:
                answer = self._take_pre_answer(alias, prompt)
                if answer is not None:
                    return answer
            request = dict(session=session, alias=alias, prompt=prompt, echo=echo,
                           done=threading.Event(), value=None)
            self._auth_request = request
        signal = self._password_prompt_signal if prompt is None else self._interactive_prompt_signal
        try:
            signal.emit(request)
            if not request['done'].wait(self._PROMPT_WAIT_SECS):
                request['done'].set()
                self._prompt_expired.emit(request)
            return request['value']
        finally:
            with self._prompt_lock:
                if self._auth_request is request:
                    self._auth_request = None

    def _show_auth_prompt(self, request):
        if (request is not getattr(self, '_auth_request', None) or request['done'].is_set()
                or request['session'] is not self._session):
            return
        alias, prompt, echo = request['alias'], request['prompt'], request['echo']
        mfa_prompt = prompt is not None and (self._is_mfa_host(alias) or self._pending_mfa is not None)
        if mfa_prompt:
            dialog = _MfaLoginDialog(self, alias=alias, reauth=True, prompt=prompt, echo=echo)
        else:
            dialog = QInputDialog(self)
            dialog.setWindowTitle(t("remote.password_title" if prompt is None else "remote.interactive_title"))
            dialog.setLabelText(t("remote.password_prompt", host=alias) if prompt is None
                                else t("remote.interactive_prompt", host=alias, prompt=prompt))
            dialog.setTextEchoMode(QLineEdit.EchoMode.Normal if echo else QLineEdit.EchoMode.Password)
        remember = None
        sess = request['session']
        if (getattr(sess, 'use_keychain', False) and alias == sess.host_config.alias
                and not mfa_prompt and not echo and (prompt is None or
                    is_login_password_prompt(prompt))):
            dialog.sizeHint()  # QInputDialog builds its layout lazily.
            label = "remote.keychain_update" if sess.has_keychain_password else "remote.keychain_save"
            remember = QCheckBox(t(label), dialog)
            dialog.layout().insertWidget(dialog.layout().count() - 1, remember)
        request['dialog'] = dialog
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if not request['done'].is_set() and request['session'] is self._session:
            if accepted:
                request['value'] = dialog.code() if mfa_prompt else dialog.textValue()
                if remember is not None:
                    sess.pending_keychain_save = (
                        (ssh_keychain.save_generation(sess.host_config), request['value'])
                        if remember.isChecked() else None)
            else:
                self._auth_cancelled = True
            request['done'].set()
        request.pop('dialog', None)
        if not sip.isdeleted(dialog):
            dialog.deleteLater()

    def _forget_keychain_password(self, host):
        try:
            ssh_keychain.forget(host)
            sess = self._session
            if getattr(sess, "use_keychain", False) and sess.host_config.credential_key == host.credential_key:
                sess.has_keychain_password = False
                sess.pending_keychain_save = None
        except (ImportError, OSError):
            QMessageBox.warning(self, t("remote.keychain_forget"), t("remote.keychain_forget_failed"))

    def get_cached_password(self, host: HostConfig) -> Optional[str]:
        sess = self._session
        if (sess is not None and sess.host_config.credential_key == host.credential_key
                and hasattr(sess, 'verified_password')):
            password = sess.verified_password()
            if password:
                return password
        return self._cached_passwords.get(host.credential_key)

    def prime_cached_password(self, host: HostConfig, password: Optional[str]):
        if password:
            self._cached_passwords[host.credential_key] = password

    def _on_recovery_finished(self, sess, error):
        if sess is not self._session or sess is not self._recovering_session:
            return
        self._recovering_session = None
        self._subtitle_label.setText(sess.host_config.alias)
        if error:
            if not self._auth_cancelled:
                self._offer_connection_retry(sess, error, recovering=True)
            return
        self._show_tree_view()
        self._populate_tree_root(restoring=True)

    def _on_host_key_degraded(self, reason: str):
        """known_hosts 加载失败 → MITM 拦截降级，非模态警告横幅提示用户。"""
        self.error_occurred.emit(reason)

    def _on_session_connected(self, sess: SSHSession):
        if sess is not self._session:
            return
        if self._download_status.session is not sess:
            self._download_status.restore_failures(sess)
        self._connecting_session = None
        self._mfa_reuse_attempt = False
        restore_path, self._restore_path = self._restore_path, None
        self._subtitle_label.setText(sess.host_config.alias)
        self._disconnect_btn.show()
        self._hosts_btn.show()
        self._reload_btn.hide()
        self._add_btn.hide()
        self._stack.setCurrentWidget(self._tree_page)
        # 若为该主机设过默认启动目录就跳过去，否则回 home
        # （目录若已失效，_populate_tree_root 的 listdir 会通过 _error_signal 提示）
        default_dir = self._get_default_dir(sess.host_config.alias)
        self._current_path = restore_path or default_dir or sess.home()
        self._set_path_bar(self._current_path)
        if restore_path:
            self._populate_tree_root(restoring=True)
        else:
            self._populate_tree_root()
        self._auto_refresh_timer.start()
        # 记住最近连上的 host，供"断线后一键重连"使用
        self._last_connected_host = sess.host_config
        # 认证过程中真的要过一次性动态码 → 记住这台主机走 MFA，下次直接弹
        # MFA 登录框先收码（用户不必自己去菜单里选）
        otp_host = False
        try:
            otp_host = sess.used_otp_auth()
        except Exception:
            logger.debug("_on_session_connected: used_otp_auth failed",
                         exc_info=True)
        if otp_host and not self._is_mfa_host(sess.host_config.alias):
            self._set_mfa_host(sess.host_config.alias,
                               _MfaLoginDialog.DEFAULT_KEEP_SECS)
        # 动态码已经用掉，答案不必再留在内存里
        self._clear_pending_mfa()
        self._touch_activity()
        if self._mfa_keep_secs > 0:
            self._idle_timer.start()
        else:
            self._idle_timer.stop()
        # 勾了「自动」的端口转发在这里挂上去（挂在同一条主连接上，不用再认证）
        self._auto_apply_forwards(sess.host_config)
        # 通知主窗口：可以开一个 SSH 终端 tab 进去。MFA 登录时用户没勾"同时开
        # 终端"就不开——终端是另一条连接，会再要一次动态码。
        if self._mfa_open_terminal and not restore_path:
            self.host_connected.emit(sess.host_config)

    def _on_session_connect_failed(self, sess: SSHSession, msg: str):
        if sess is not self._session:
            return
        self._connecting_session = None
        if hasattr(sess, 'verified_password'):
            self.prime_cached_password(sess.host_config, sess.verified_password())
        self._clear_pending_mfa()
        self._idle_timer.stop()
        # 丢弃的会话要真正关掉：否则每次失败留一个空闲 executor 线程和 QObject
        try:
            sess.disconnect()
        except Exception:
            logger.debug("_on_session_connect_failed: disconnect failed", exc_info=True)
        # 复用旧主连接的尝试失败（套接字是陈的/主连接已过期）→ 不报错，
        # 直接回到 MFA 登录框要一个新码，用户感知就是「该重新登录了」
        if getattr(self, '_mfa_reuse_attempt', False):
            self._mfa_reuse_attempt = False
            host = sess.host_config
            logger.info("[RemoteExplorerPanel] stale ssh master for %s (%s), "
                        "asking for a fresh code", host.alias, msg)
            self._session = None
            self._subtitle_label.setText("")
            self._add_btn.show()
            self._reload_btn.show()
            self._hosts_btn.hide()
            restore_path = self._restore_path
            self._mfa_login(host, allow_reuse=False)
            if self._connecting_session is not None and self._session.host_config.credential_key == host.credential_key:
                self._restore_path = restore_path
            return
        self._subtitle_label.setText("")
        self._add_btn.show()
        self._reload_btn.show()
        self._hosts_btn.hide()
        self._session = None
        if self._auth_cancelled:
            return
        self._offer_connection_retry(sess, msg)

    @staticmethod
    def _connection_hint(error, *, disconnected=False):
        text = error.casefold()
        for key, hints in (
            ("host_key", ("host key verification", "host key for ", "host identification has changed",
                          "hostkey mismatch", "badhostkeyexception", "known_hosts")),
            ("auth", ("authentication failed", "authentication required", "permission denied",
                      "authentication methods", "authentication type", "too many authentication",
                      "private key file is encrypted", "认证失败")),
            ("timeout", ("timed out", "timeout", "超时")),
            ("refused", ("connection refused", "actively refused")),
            ("unreachable", ("unable to connect to port", "unreachable", "no route to host",
                             "could not resolve hostname", "name or service not known",
                             "nodename nor servname", "name resolution", "network is down")),
        ):
            if any(hint in text for hint in hints):
                return t("remote.ssh_" + key)
        return t("remote.ssh_lost" if disconnected else "notice.ssh")

    def _connection_prompt(self, host, error, *, recovering=False, disconnected=False):
        buttons = QMessageBox.StandardButton
        if recovering:
            title = t("remote.ssh_reconnect_failed_title")
        elif disconnected:
            title = t("remote.disconnected_title")
        else:
            title = t("remote.connect_failed_title")
        if self._reconnect_dialog_open:
            return buttons.Cancel
        cause = error.removeprefix(f"{t('ssh.reconnect_failed')} ({host.alias})")
        self._reconnect_dialog_open = True
        try:
            return QMessageBox.warning(
                self, title, self._connection_hint(cause, disconnected=disconnected and not recovering),
                buttons.Retry | buttons.Cancel, buttons.Retry, details=error,
                subject=host.alias, action=t("remote.reconnect") if recovering or disconnected else None,
            )
        finally:
            self._reconnect_dialog_open = False

    def _offer_connection_retry(self, sess, error, *, recovering=False):
        host = sess.host_config
        buttons = QMessageBox.StandardButton
        generation = self._top_level_gen
        reply = self._connection_prompt(host, error, recovering=recovering)
        if (reply == buttons.Retry and not sip.isdeleted(self)
                and self._top_level_gen == generation
                and self._session is (sess if recovering else None)):
            self._connect_to(host)

    def _disconnect(self, *, forget=True):
        self._download_status.reset(remember_failures=True)
        # 取消独立搜索通道及 SFTP 回退链，并停止防抖。
        self._search_gen += 1
        self._search_timer.stop()
        self._exit_search()
        # 还在等密码/动态码答复的工作线程先放走（它们没阻塞在 socket 上，
        # 关 socket 对它们无效）
        self._pending_edit = None
        sess, self._session = self._session, None
        self._connecting_session = self._recovering_session = None
        self._restore_path = None
        self._last_connected_host = None
        self._top_level_gen += 1
        self._displayed_root = None
        self._root_listing_pending = False
        self._cancel_pending_prompts()
        if sess is not None:
            if not forget and hasattr(sess, 'verified_password'):
                self.prime_cached_password(sess.host_config, sess.verified_password())
            try:
                sess.disconnect()
            except Exception as e:
                logger.debug(f"[RemoteExplorerPanel] disconnect failed: {e}")
            self._session = None
        self._auto_refresh_timer.stop()
        self._idle_timer.stop()
        self._auto_refresh_fingerprints.clear()
        self._auto_refresh_pending = 0
        # 断开即清空内存里的密码缓存与未用完的动态码，缩短敏感数据驻留时间
        if forget:
            self._cached_passwords.clear()
        self._clear_pending_mfa()
        self._stack.setCurrentWidget(self._hosts_page)
        self._tree.clear()
        self._subtitle_label.setText("")
        self._add_btn.show()
        self._reload_btn.show()
        self._hosts_btn.hide()
        self._disconnect_btn.hide()

    def closeEvent(self, event):
        self._disconnect()
        super().closeEvent(event)

    # ---------- 文件树 ----------

    @staticmethod
    def _submit_listing(session, path, use_cache=True, *, outdated=None):
        browse = getattr(type(session), 'submit_listing', None)
        if browse is not None:
            return browse(session, path, use_cache, outdated=outdated)
        if outdated is not None:
            def listdir():
                return [] if outdated() else session.listdir(path)
            return session.submit(listdir)
        if use_cache:
            return session.submit(session.listdir, path)
        return session.submit(session.listdir, path, False)

    def _on_root_loaded(self, sess, gen, entries):
        if sess is self._session and gen == self._top_level_gen:
            self._root_listing_pending = False
            self._top_level_ready.emit(entries)

    def _on_root_failed(self, sess, gen, error, restoring):
        if sess is not self._session or gen != self._top_level_gen:
            return
        self._root_listing_pending = False
        if restoring and isinstance(error, (FileNotFoundError, NotADirectoryError)):
            home = sess.home()
            if self._current_path != home:
                self._current_path = home
                self._set_path_bar(home)
                self._populate_tree_root()
                self.error_occurred.emit(t("remote.restored_home"))
                return
        self._toast_error(str(error))

    def _populate_tree_root(self, *, restoring=False):
        """加载当前路径的内容到顶层（不再包一层 path 节点）

        和本地 Explorer 行为一致：path 在路径栏里显示，文件/目录直接平铺在树根。
        """
        if self._pending_edit and self._pending_edit[0] != self._current_path:
            self._pending_edit = None
        # 任何导航（上一级/主目录/路径栏/刷新/双击进目录）都退出搜索态：
        # 清掉搜索框、作废在途搜索、恢复显示文件树。
        if self._search_edit.text():
            self._search_edit.blockSignals(True)
            self._search_edit.clear()
            self._search_edit.blockSignals(False)
            self._search_gen += 1
        self._exit_search()
        self._touch_activity()   # 导航/刷新算用户活动（自动刷新轮询不算）
        # 整树重建 → 旧的自动刷新指纹全部失效，等 _apply_top_level 后重新基线
        self._auto_refresh_fingerprints.clear()
        if self._session is None:
            self._tree.clear()
            return
        # Keep the current tree visible until the requested listing arrives.
        self._top_level_gen += 1
        gen = self._top_level_gen
        self._root_listing_pending = True
        self._auto_refresh_pending = 0
        # path 已变 → 更新 ★/☆ 指示
        self._update_bookmark_btn_state()
        sess = self._session
        path = self._current_path or "/"
        try:
            fut = self._submit_listing(sess, path, outdated=lambda: gen != self._top_level_gen)
        except RuntimeError as exc:
            self._on_root_failed(sess, gen, exc, restoring)
            return

        def on_done(f):
            try:
                entries: list[RemoteEntry] = f.result()
            except Exception as e:
                # 在 SSH 工作线程里只能通过信号回 UI 线程，QTimer 在这里不灵
                if not sip.isdeleted(self):
                    self._root_failed.emit(sess, gen, e, restoring)
                return
            # 其间又发起过新的 populate（换目录/再刷新）→ 旧结果作废，
            # 否则慢的那个后到会把新目录的内容盖掉
            if sess is not self._session or gen != self._top_level_gen:
                return
            if not sip.isdeleted(self):
                self._root_loaded.emit(sess, gen, entries)
        fut.add_done_callback(on_done)

    # ---- 隐藏文件显示开关（持久化到共享配置） ----

    CONFIG_KEY_SHOW_HIDDEN = 'remote_explorer_show_hidden'
    CONFIG_KEY_FORWARD_TOOLBAR = 'remote_explorer_forward_on_toolbar'

    def _sync_forward_toolbar(self):
        self._forward_btn.setVisible(self._forward_on_toolbar and (
            ssh_control.is_supported() or independent_forward.is_supported()))

    def _set_forward_on_toolbar(self, enabled):
        if app_config.update_config({self.CONFIG_KEY_FORWARD_TOOLBAR: enabled},
                                    description='remote-forward-toolbar'):
            for panel in tuple(_FORWARD_PANELS):
                if not sip.isdeleted(panel):
                    panel._forward_on_toolbar = enabled
                    panel._sync_forward_toolbar()

    def _open_toolbar_forwards(self):
        session = self._session
        if session is not None and self._connecting_session is None:
            self._show_forwards_dialog(session.host_config)

    def _load_show_hidden(self) -> bool:
        cfg = app_config.read_config()
        return bool(cfg.get(self.CONFIG_KEY_SHOW_HIDDEN, True))

    def _save_show_hidden(self):
        app_config.update_config({self.CONFIG_KEY_SHOW_HIDDEN: self._show_hidden},
                                 description='remote-explorer')

    # ---- 每台主机的默认启动目录（按别名持久化到共享配置） ----

    CONFIG_KEY_DEFAULT_DIRS = 'remote_explorer_default_dirs'

    def _load_default_dirs(self) -> dict:
        dirs = app_config.read_config().get(self.CONFIG_KEY_DEFAULT_DIRS)
        return dict(dirs) if isinstance(dirs, dict) else {}

    def _get_default_dir(self, alias: str) -> Optional[str]:
        """取某台主机记住的默认启动目录；没有则返回 None。"""
        if not alias:
            return None
        val = self._load_default_dirs().get(alias)
        return val if isinstance(val, str) and val else None

    def _set_default_dir(self, alias: str, path: Optional[str]):
        """记住 / 清除某台主机的默认启动目录（path=None 表示清除）。"""
        if not alias:
            return

        def _apply(cfg):
            dirs = cfg.get(self.CONFIG_KEY_DEFAULT_DIRS)
            if not isinstance(dirs, dict):
                dirs = {}
            if path:
                dirs[alias] = path
            else:
                dirs.pop(alias, None)
            cfg[self.CONFIG_KEY_DEFAULT_DIRS] = dirs

        app_config.update_config_with(_apply, description='remote-default-dir')

    def _set_current_as_default_dir(self):
        """把当前所在目录设为当前主机的默认启动目录。"""
        if self._session is None:
            return
        path = self._current_path or self._session.home()
        self._set_default_dir(self._session.host_config.alias, path)

    def _clear_default_dir(self):
        """清除当前主机的默认启动目录（下次连接回到 home）。"""
        if self._session is None:
            return
        self._set_default_dir(self._session.host_config.alias, None)

    # ---- 排序方式（持久化到共享配置） ----

    CONFIG_KEY_SORT_KEY = 'remote_explorer_sort_key'
    CONFIG_KEY_SORT_DESC = 'remote_explorer_sort_desc'
    _SORT_KEYS = ('name', 'modified', 'size', 'type')

    def _load_sort(self) -> tuple:
        cfg = app_config.read_config()
        key = cfg.get(self.CONFIG_KEY_SORT_KEY, 'name')
        if key not in self._SORT_KEYS:
            key = 'name'
        return key, bool(cfg.get(self.CONFIG_KEY_SORT_DESC, False))

    def _save_sort(self):
        app_config.update_config({
            self.CONFIG_KEY_SORT_KEY: self._sort_key,
            self.CONFIG_KEY_SORT_DESC: self._sort_desc,
        }, description='remote-sort')

    # ---- 主机列表排序（持久化到共享配置） ----
    # 'manual'：用户自定顺序（可拖拽），存别名列表；'alias'/'host'：按字段升序。
    CONFIG_KEY_HOST_SORT = 'remote_explorer_host_sort'
    CONFIG_KEY_HOST_ORDER = 'remote_explorer_host_order'
    _HOST_SORT_MODES = ('manual', 'alias', 'host')

    def _load_host_sort(self) -> str:
        mode = app_config.read_config().get(self.CONFIG_KEY_HOST_SORT, 'manual')
        return mode if mode in self._HOST_SORT_MODES else 'manual'

    def _save_host_sort(self):
        app_config.update_config({self.CONFIG_KEY_HOST_SORT: self._host_sort},
                                 description='remote-host-sort')

    def _load_host_order(self) -> list:
        order = app_config.read_config().get(self.CONFIG_KEY_HOST_ORDER)
        return [a for a in order if isinstance(a, str)] if isinstance(order, list) else []

    def _save_host_order(self, order: list):
        app_config.update_config({self.CONFIG_KEY_HOST_ORDER: list(order)},
                                 description='remote-host-order')

    def _sorted_hosts(self, hosts: list) -> list:
        """按当前主机排序模式排列。manual 用保存的别名顺序（新主机/未记录的
        排到末尾，保持彼此相对顺序）；alias/host 按对应字段不区分大小写升序。"""
        if self._host_sort == 'alias':
            return sorted(hosts, key=lambda h: (h.alias or '').lower())
        if self._host_sort == 'host':
            return sorted(hosts, key=lambda h: ((h.hostname or '').lower(), h.port))
        # manual
        order = self._load_host_order()
        rank = {a: i for i, a in enumerate(order)}
        # 未在保存顺序里的主机排到末尾，按原有相对顺序稳定保留
        return sorted(hosts, key=lambda h: rank.get(h.alias, len(order)))

    def _set_host_sort(self, mode: str):
        if mode not in self._HOST_SORT_MODES or mode == self._host_sort:
            return
        self._host_sort = mode
        self._save_host_sort()
        self._populate_hosts_list()

    def _on_hosts_reordered(self, *args):
        """拖拽改变顺序后（仅 manual 模式）：把当前列表顺序存成新的手动顺序。"""
        if self._host_sort != 'manual':
            return
        order = []
        for i in range(self._hosts_list.count()):
            h = self._hosts_list.item(i).data(_ROLE_ENTRY)
            if h is not None:
                order.append(h.alias)
        self._save_host_order(order)

    def _sorted_entries(self, entries):
        """按当前排序方式排序，文件夹始终置顶（保持远程一贯行为）。

        用 Python 稳定排序分层处理：先按名称做基准，再按主键排序，
        最后用稳定排序把目录拎到前面 —— 这样目录组、文件组内部都按主键有序。
        """
        if not entries:
            return entries
        key = self._sort_key
        reverse = self._sort_desc
        out = sorted(entries, key=lambda e: e.name.lower())
        if key == 'modified':
            out.sort(key=lambda e: e.mtime, reverse=reverse)
        elif key == 'size':
            out.sort(key=lambda e: e.size, reverse=reverse)
        elif key == 'type':
            out.sort(key=lambda e: posixpath.splitext(e.name)[1].lower(),
                     reverse=reverse)
        elif reverse:  # name 降序
            out.sort(key=lambda e: e.name.lower(), reverse=True)
        # 目录始终置顶（稳定排序保留上面的组内顺序）
        out.sort(key=lambda e: not e.is_dir)
        return out

    def get_sort(self) -> tuple:
        return self._sort_key, self._sort_desc

    def set_sort(self, key: str, desc: bool):
        """设置排序方式：持久化 + 重建当前可见目录（已展开子树会收起）。"""
        if key not in self._SORT_KEYS:
            key = 'name'
        desc = bool(desc)
        if key == self._sort_key and desc == self._sort_desc:
            return
        self._sort_key = key
        self._sort_desc = desc
        self._save_sort()
        self._auto_refresh_fingerprints.clear()
        if self._session is not None:
            self._populate_tree_root()

    def _visible_entries(self, entries):
        """根据开关过滤掉以点开头的隐藏条目（在条目刚到达 UI 线程时统一过滤，
        这样指纹比对、建项、增量刷新看到的都是同一份"可见集合"）。"""
        if self._show_hidden or not entries:
            return entries
        return [e for e in entries if not e.name.startswith('.')]

    def _show_settings_menu(self):
        """齿轮按钮：弹出视图设置菜单（含"显示隐藏文件"开关）。"""
        menu = QMenu(self)
        accent = self.theme.get('accent_color', '#667eea')
        border = self.theme.get('border_color', '#3d3d5c')
        bg = self.theme.get('bg_medium', '#2d2d44')
        text = self.theme.get('text_color', '#eaeaea')
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {bg}; color: {text};
                border: 1px solid {border}; border-radius: 6px; padding: 4px;
            }}
            QMenu::item {{ padding: 6px 24px 6px 12px; border-radius: 4px; }}
            QMenu::item:selected {{ background-color: {accent}; }}
        """)
        act = menu.addAction(t("remote.show_hidden_files"))
        act.setCheckable(True)
        act.setChecked(self._show_hidden)
        act.toggled.connect(self._set_show_hidden)

        # 排序方式子菜单（名称 / 修改日期 / 大小 / 类型 + 升/降序）
        menu.addSeparator()
        sort_menu = menu.addMenu(t("sort.by"))
        sort_menu.setStyleSheet(menu.styleSheet())
        sort_group = QActionGroup(sort_menu)
        sort_group.setExclusive(True)
        for key, label in (('name', t("sort.name")), ('modified', t("sort.modified")),
                           ('size', t("sort.size")), ('type', t("sort.type"))):
            a = sort_menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(key == self._sort_key)
            sort_group.addAction(a)
            a.triggered.connect(
                lambda checked=False, k=key: self.set_sort(k, self._sort_desc))
        sort_menu.addSeparator()
        order_group = QActionGroup(sort_menu)
        order_group.setExclusive(True)
        for desc, label in ((False, t("sort.ascending")), (True, t("sort.descending"))):
            a = sort_menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(desc == self._sort_desc)
            order_group.addAction(a)
            a.triggered.connect(
                lambda checked=False, d=desc: self.set_sort(self._sort_key, d))

        fwd_act = None
        # 已连接时：端口转发 + 把当前目录设为该主机默认启动目录 / 清除
        if self._session is not None:
            menu.addSeparator()
            alias = self._session.host_config.alias
            if ssh_control.is_supported() or independent_forward.is_supported():
                if not self._forward_on_toolbar:
                    fwd_act = menu.addAction(t("remote.fwd_menu"))
                    forward_host = self._session.host_config
                pin_forward = menu.addAction(t("remote.fwd_show_in_toolbar"))
                pin_forward.setCheckable(True)
                pin_forward.setChecked(self._forward_on_toolbar)
                pin_forward.toggled.connect(self._set_forward_on_toolbar)
            set_act = menu.addAction(t("remote.set_default_dir"))
            set_act.triggered.connect(self._set_current_as_default_dir)
            current_default = self._get_default_dir(alias)
            if current_default:
                clear_act = menu.addAction(
                    t("remote.clear_default_dir", path=current_default)
                )
                clear_act.triggered.connect(self._clear_default_dir)

        chosen = menu.exec(self._settings_btn.mapToGlobal(
            self._settings_btn.rect().bottomLeft()
        ))
        menu.deleteLater()
        if fwd_act is not None and chosen is fwd_act:
            self._show_forwards_dialog(forward_host)

    def _set_show_hidden(self, show: bool):
        """切换是否显示隐藏文件：持久化 + 重建当前可见目录。"""
        show = bool(show)
        if show == self._show_hidden:
            return
        self._show_hidden = show
        self._save_show_hidden()
        # 重新拉取根目录与所有已展开子树，让过滤结果立即生效
        self._auto_refresh_fingerprints.clear()
        if self._session is not None:
            self._populate_tree_root()

    @classmethod
    def _make_item(cls, e: RemoteEntry) -> QTreeWidgetItem:
        """Build a remote row and defer fetching directory children until expansion."""
        item = _RemoteFileItem([e.name])
        item.setData(0, _ROLE_ENTRY, e)
        item.setData(0, _ROLE_LOADED, False)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        if e.is_dir:
            # 占位让箭头出现，展开时才真正去 listdir
            item.addChild(QTreeWidgetItem(["…"]))
        return item

    def _apply_top_level(self, entries: list[RemoteEntry]):
        """把目录内容直接放到树根（批量插入 + 关闭重绘减少卡顿）"""
        entries = self._sorted_entries(self._visible_entries(entries))
        try:
            self._tree.setUpdatesEnabled(False)
            self._tree.clear()
            items: list[QTreeWidgetItem] = []
            for e in entries:
                items.append(self._make_item(e))
            if items:
                self._tree.addTopLevelItems(items)
            self._displayed_root = self._current_path
            # 把这次 populate 的内容立即记成自动刷新的基线 —— 否则下一次 poll
            # 会把 "manual populate 之后服务器又写了新文件" 错过去
            self._auto_refresh_fingerprints[self._current_path] = (
                self._entries_fingerprint(entries, self._sort_key)
            )
        except RuntimeError:
            return
        finally:
            try:
                self._tree.setUpdatesEnabled(True)
            except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
                pass
        # 刚新建的条目若已进树 → 直接进入原地重命名
        self._maybe_start_pending_edit()

    def _on_item_expanded(self, item: QTreeWidgetItem):
        if item.data(0, _ROLE_LOADED):
            return  # 已加载 / 请求在途：重复展开不重复发请求
        entry: RemoteEntry = item.data(0, _ROLE_ENTRY)
        if not entry or not entry.is_dir:
            return
        if self._session is None:
            return  # 未连接：保持未加载态，连上后再展开会重试
        # 先标记，再把占位改成"加载中…"——listdir 在后台 executor 跑，
        # 结果通过 _subtree_ready/_subtree_failed 信号回 UI 线程
        item.setData(0, _ROLE_LOADED, True)
        self._set_dir_placeholder(item, t("remote.loading"))
        self._fill_children(item, entry.path)

    def _on_refresh(self):
        # 用户点刷新 → 绕过缓存，重新拉
        if self._session is not None:
            self._session.invalidate_cache(
                None if not self._search_results.isHidden() else self._current_path)
        self._refresh_current_view()

    def _refresh_current_view(self):
        """After file operations, retain the query and coalesce search refreshes."""
        if not self._search_results.isHidden() and self._search_edit.text().strip():
            self._on_search_text_changed(self._search_edit.text())
        else:
            self._populate_tree_root()

    # ---------- 自动刷新（轮询）----------

    def _auto_refresh_tick(self):
        """每 10s 触发一次：拉根 + 已展开目录，做指纹对比 + 增量更新"""
        if self._recovering_session is not None or self._session is None or not self._session.is_connected():
            return
        if not self.isVisible():
            return  # 看不见的 panel 不浪费带宽
        if self._root_listing_pending or self._auto_refresh_pending > 0:
            return  # 上一轮还没回来，跳过这次
        if self._active_transfer_job() is not None:
            # Give interactive requests priority and avoid reordering the tree
            # while a batch writes into it. The batch refreshes on completion.
            return
        targets = self._collect_auto_refresh_paths()
        if not targets:
            return
        sess = self._session
        self._auto_refresh_pending = len(targets)
        for path in targets:
            self._submit_auto_refresh(sess, path)

    def _collect_auto_refresh_paths(self) -> list[str]:
        """根 + 所有已展开且已加载的子目录的路径，去重，cap 在 8 个以内"""
        out: list[str] = [self._current_path]
        if self._displayed_root != self._current_path:
            return out

        def walk(item: QTreeWidgetItem):
            if not item.isExpanded():
                return
            if not item.data(0, _ROLE_LOADED):
                return  # 占位状态 → 真展开时才会拉 listdir
            entry: RemoteEntry = item.data(0, _ROLE_ENTRY)
            if item.childCount() and item.child(0).data(0, _ROLE_ENTRY) is None:
                # Let the explicit directory listing replace its loading placeholder first.
                return
            if entry is not None and entry.is_dir:
                out.append(entry.path)
                for i in range(item.childCount()):
                    walk(item.child(i))

        for i in range(self._tree.topLevelItemCount()):
            walk(self._tree.topLevelItem(i))

        # 去重 + 限流
        seen = set()
        deduped: list[str] = []
        for p in out:
            if p in seen:
                continue
            seen.add(p)
            deduped.append(p)
            if len(deduped) >= 8:
                break
        return deduped

    def _submit_auto_refresh(self, sess: SSHSession, path: str):
        # use_cache=False —— 强制从服务器拉，否则 30s TTL 内永远拿到旧的
        gen = self._top_level_gen
        subtree = None
        if path != self._current_path:
            item = self._find_item_by_path(path)
            if item is not None:
                subtree = (item, item.data(0, _ROLE_REQ_GEN))
        fut = self._submit_listing(sess, path, False)

        def on_done(f):
            try:
                entries = f.result()
            except Exception:
                entries = None
            # 通过信号回 UI 线程
            if not sip.isdeleted(self):
                self._auto_refresh_result.emit(sess, gen, path, subtree, entries)

        fut.add_done_callback(on_done)

    def _on_auto_refresh_result(self, sess, gen, path: str, subtree, entries):
        """worker 线程 listdir 完成后回到 UI 线程：指纹对比 + 增量更新。

        基线由 _apply_top_level / _apply_children 在 populate 时建立，所以
        即使首次 poll，也能与"已经展示的内容"做差异比较 —— 不会再像之前
        那样把"manual populate 之后但首次 poll 之前出现的新文件"白白吃掉。
        """
        try:
            if sess is not self._session or gen != self._top_level_gen:
                return
            self._auto_refresh_pending = max(0, self._auto_refresh_pending - 1)
            if subtree is not None:
                item, generation = subtree
                if (sip.isdeleted(item) or item.treeWidget() is not self._tree
                        or generation != item.data(0, _ROLE_REQ_GEN)):
                    return
            if entries is None:
                # 网络错误或目录不存在了：清掉指纹，下次会重新建基线
                self._auto_refresh_fingerprints.pop(path, None)
                return
            if path == self._current_path and path != self._displayed_root:
                self._apply_top_level(entries)
                return
            # 与建项/基线保持一致：隐藏开关关闭时先滤掉点开头的条目
            entries = self._visible_entries(entries)
            fp = self._entries_fingerprint(entries, self._sort_key)
            old_fp = self._auto_refresh_fingerprints.get(path)
            self._auto_refresh_fingerprints[path] = fp
            if fp == old_fp:
                return
            self._auto_refresh_apply(path, entries)
        except RuntimeError:
            # widget 已销毁
            return

    def _auto_refresh_apply(self, path: str, entries: list):
        """Reconcile changed rows without rebuilding unaffected selections and subtrees."""
        if path == self._current_path:
            parent = self._tree.invisibleRootItem()
        else:
            parent = self._find_item_by_path(path)
            if parent is None or not parent.data(0, _ROLE_LOADED):
                return

        wanted = {entry.name: entry.is_dir for entry in entries}
        kept = {}
        for row in reversed(range(parent.childCount())):
            item = parent.child(row)
            entry = item.data(0, _ROLE_ENTRY)
            if entry is None or wanted.get(entry.name) != entry.is_dir:
                parent.takeChild(row)
            else:
                kept[entry.name] = item

        reorder = False
        for row, entry in enumerate(self._sorted_entries(entries)):
            item = kept.get(entry.name)
            if item is None:
                item = self._make_item(entry)
                parent.insertChild(row, item)
            elif item.data(0, _ROLE_ENTRY) != entry:
                item.setData(0, _ROLE_ENTRY, entry)
            item.sort_rank = row
            if parent.child(row) is not item:
                reorder = True
        if reorder:
            parent.sortChildren(0, Qt.SortOrder.AscendingOrder)

    def _find_item_by_path(self, path: str) -> Optional[QTreeWidgetItem]:
        """在树里 DFS 找 entry.path == path 的 QTreeWidgetItem"""
        def dfs(item: QTreeWidgetItem) -> Optional[QTreeWidgetItem]:
            e: RemoteEntry = item.data(0, _ROLE_ENTRY)
            if e is not None and e.path == path:
                return item
            for i in range(item.childCount()):
                hit = dfs(item.child(i))
                if hit is not None:
                    return hit
            return None

        for i in range(self._tree.topLevelItemCount()):
            hit = dfs(self._tree.topLevelItem(i))
            if hit is not None:
                return hit
        return None

    # ---------- 书签 ----------

    def _show_bookmark_menu(self):
        """弹出书签菜单：添加/移除当前路径 + 已保存书签列表"""
        if self._session is None:
            return
        host = self._session.host_config.alias
        cwd = self._current_path or "/"
        menu = self._make_menu()

        # 顶部：加/删 当前路径
        if remote_bookmarks.is_bookmarked(host, cwd):
            act = QAction(t("remote.bookmark_remove", path=cwd), self)
            act.triggered.connect(lambda: self._toggle_bookmark(cwd, add=False))
        else:
            act = QAction(t("remote.bookmark_add", path=cwd), self)
            act.triggered.connect(lambda: self._toggle_bookmark(cwd, add=True))
        menu.addAction(act)
        menu.addSeparator()

        entries = remote_bookmarks.list_for(host)
        if not entries:
            placeholder = QAction(t("remote.bookmarks_empty"), self)
            placeholder.setEnabled(False)
            menu.addAction(placeholder)
        else:
            for p in entries:
                act_jump = QAction(p, self)
                act_jump.triggered.connect(lambda checked=False, path=p: self._goto_bookmark(path))
                menu.addAction(act_jump)
            menu.addSeparator()
            act_clear = QAction(t("remote.bookmarks_clear"), self)
            act_clear.triggered.connect(lambda: self._clear_bookmarks(host))
            menu.addAction(act_clear)

        # 弹在按钮正下方
        pos = self._bookmark_btn.mapToGlobal(self._bookmark_btn.rect().bottomLeft())
        menu.exec(pos)
        # 状态可能变了 → 更新按钮显示
        self._update_bookmark_btn_state()

    def _toggle_bookmark(self, path: str, add: bool):
        if self._session is None:
            return
        host = self._session.host_config.alias
        if add:
            remote_bookmarks.add(host, path)
        else:
            remote_bookmarks.remove(host, path)
        self._update_bookmark_btn_state()

    def _goto_bookmark(self, path: str):
        """跳到一个已保存的书签路径（先 stat 防止路径已失效）"""
        if self._session is None:
            return
        sess = self._session
        fut = sess.submit(sess.stat, path)

        def on_done(f):
            try:
                entry: RemoteEntry = f.result()
            except Exception as e:
                self._error_signal.emit(str(e))
                return
            self._stat_resolved.emit(entry, path)
        fut.add_done_callback(on_done)

    def _clear_bookmarks(self, host: str):
        # 二次确认：清空书签不可撤销，避免误点
        entries = remote_bookmarks.list_for(host)
        if not entries:
            return  # 本来就没书签，没什么可清的
        reply = QMessageBox.question(
            self,
            t("remote.bookmarks_clear_confirm_title"),
            t("remote.bookmarks_clear_confirm_msg", host=host, count=len(entries)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,  # 默认聚焦 No，避免回车误清
            action=t("log.clear"), danger=True,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        remote_bookmarks.clear_for(host)
        self._update_bookmark_btn_state()

    def _update_bookmark_btn_state(self):
        """根据当前路径是否已收藏，切换实心 ★ / 空心 ☆ 图标"""
        color = getattr(self, '_icon_color', '#eaeaea')
        if self._session is None:
            self._bookmark_btn.setIcon(_make_git_tool_icon('star', color))
            return
        host = self._session.host_config.alias
        cwd = self._current_path or "/"
        starred = remote_bookmarks.is_bookmarked(host, cwd)
        kind = 'star_filled' if starred else 'star'
        self._bookmark_btn.setIcon(_make_git_tool_icon(kind, color))

    @staticmethod
    def _set_dir_placeholder(item: QTreeWidgetItem, text: str):
        """把目录项下的占位子项（没挂 RemoteEntry 的）统一改成指定文案；
        没有占位时补一个。占位不可选中/编辑，仅作状态展示。"""
        try:
            placeholders = [item.child(i) for i in range(item.childCount())
                            if item.child(i).data(0, _ROLE_ENTRY) is None]
            if not placeholders:
                ph = QTreeWidgetItem([text])
                ph.setFlags(Qt.ItemFlag.NoItemFlags)
                item.addChild(ph)
                return
            for ph in placeholders:
                ph.setText(0, text)
                ph.setFlags(Qt.ItemFlag.NoItemFlags)
        except RuntimeError:
            pass  # item 已被销毁

    def _fill_children(self, parent_item: QTreeWidgetItem, path: str):
        if self._session is None:
            # 拿不到会话：还原未加载态，下次展开重试
            parent_item.setData(0, _ROLE_LOADED, False)
            return
        sess = self._session
        self._touch_activity()   # 展开目录算用户活动
        # 每次请求给该节点发一个递增的 generation；响应回来时 gen 失配
        # 说明节点其间被刷新/重新请求过，旧结果直接丢弃（防竞态串台）。
        gen = (parent_item.data(0, _ROLE_REQ_GEN) or 0) + 1
        parent_item.setData(0, _ROLE_REQ_GEN, gen)
        try:
            fut = self._submit_listing(sess, path)
        except RuntimeError as exc:
            self._on_subtree_failed(parent_item, gen, str(exc))
            return

        def on_done(f):
            if sip.isdeleted(self) or sip.isdeleted(parent_item):
                return
            try:
                entries: list[RemoteEntry] = f.result()
            except Exception as e:
                self._subtree_failed.emit(parent_item, gen, str(e))
                return
            self._subtree_ready.emit(parent_item, gen, entries)
        fut.add_done_callback(on_done)

    def _on_subtree_failed(self, parent_item: QTreeWidgetItem, gen: int, msg: str):
        """展开目录的 listdir 失败：占位项显示错误文案；
        还原未加载态，收起再展开即可重试。"""
        try:
            if sip.isdeleted(parent_item) or parent_item.treeWidget() is not self._tree:
                return
            if gen != (parent_item.data(0, _ROLE_REQ_GEN) or 0):
                return  # 过期响应：其间已发起过新请求，由新请求负责收尾
            parent_item.setData(0, _ROLE_LOADED, False)
            self._set_dir_placeholder(
                parent_item, t("remote.load_failed", error=msg))
        except RuntimeError:
            return  # item 已被销毁（整树重建/断开）
        # 断线类错误仍走统一提示（带"一键重连"对话框）
        if self._looks_like_disconnect(msg):
            self._toast_error(msg)

    def _apply_children(self, parent_item: QTreeWidgetItem, gen: int,
                        entries: list[RemoteEntry]):
        # 父项可能已被释放（断开/整树重建），守一下；gen 失配说明该节点
        # 其间被刷新/重新请求过，这份结果已过期，直接丢弃。
        entries = self._sorted_entries(self._visible_entries(entries))
        try:
            if sip.isdeleted(parent_item) or parent_item.treeWidget() is not self._tree:
                return
            if gen != (parent_item.data(0, _ROLE_REQ_GEN) or 0):
                return
            self._tree.setUpdatesEnabled(False)
            parent_item.takeChildren()
            children: list[QTreeWidgetItem] = []
            for e in entries:
                children.append(self._make_item(e))
            if children:
                parent_item.addChildren(children)
            # 同 _apply_top_level：把这次 populate 立刻当作自动刷新基线
            parent_entry: RemoteEntry = parent_item.data(0, _ROLE_ENTRY)
            if parent_entry is not None:
                self._auto_refresh_fingerprints[parent_entry.path] = (
                    self._entries_fingerprint(entries, self._sort_key)
                )
        except RuntimeError:
            return
        finally:
            try:
                self._tree.setUpdatesEnabled(True)
            except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
                pass
        # 刚新建的条目若已进树 → 直接进入原地重命名
        self._maybe_start_pending_edit()

    @staticmethod
    def _entries_fingerprint(entries, sort_key='name') -> frozenset:
        if sort_key == 'size':
            return frozenset((e.name, e.is_dir, e.size) for e in entries)
        if sort_key == 'modified':
            return frozenset((e.name, e.is_dir, e.mtime) for e in entries)
        return frozenset((e.name, bool(e.is_dir)) for e in entries)

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _col: int):
        entry: RemoteEntry = item.data(0, _ROLE_ENTRY)
        if not entry:
            return
        if entry.is_dir:
            # 双击目录 = 进入它，重置树根
            self._current_path = entry.path
            self._set_path_bar(self._current_path)
            self._populate_tree_root()
        else:
            self._open_remote_file(entry)

    # ---------- 文件搜索（递归、多关键词组合） ----------

    def _on_search_text_changed(self, _text: str):
        """输入变化：空 → 立即退出搜索；非空 → 防抖后发起递归搜索。"""
        self._pending_edit = None
        self._search_gen += 1  # 让上一轮后台结果作废
        if self._session is None or not self._search_edit.text().strip():
            self._search_timer.stop()
            self._exit_search()
            return
        self._tree.hide()
        self._search_results.show_pending()
        self._search_timer.start()

    def _exit_search(self):
        """退出搜索态：隐藏结果列表，恢复正常文件树。"""
        self._search_results.setVisible(False)
        self._search_results.clear()
        self._tree.setVisible(True)

    def _start_search(self):
        """Prefer a streaming server scan; fall back to interleaved SFTP listing."""
        if self._session is None:
            return
        query = self._search_edit.text().strip()
        tokens = parse_search_tokens(query)
        if not tokens:
            self._exit_search()
            return
        # 每次发起都占一个唯一 generation：万一本方法被重复调用，旧链条会因
        # gen 失配自动停下，绝不会出现两条同 gen 链并行、重复列举/重复出结果。
        self._search_gen += 1
        gen = self._search_gen
        sess = self._session
        root = self._current_path or "/"

        # 遍历状态通过参数显式贯穿各回调（不放 self.*），这样即便用户又发起了
        # 新搜索，旧链条也只会改它自己那份 state，绝不会污染新搜索。
        state = {
            'queue': deque([(root, 0)]),
            'results': [],
            'dirs': 0,
            'tokens': tokens,
            'show_hidden': self._show_hidden,
            'sess': sess,
            'started': time.monotonic(),
            'published': 0,
            'last_publish': 0.0,
            'truncated': False,
        }
        def run():
            def on_batch(entries, truncated, done):
                if gen != self._search_gen:
                    return
                state['results'].extend(entries)
                self._search_result_signal.emit(
                    gen, list(state['results']), truncated, not done)
            try:
                sess.search_names(
                    root, tokens, state['show_hidden'], self._SEARCH_MAX_RESULTS,
                    self._SEARCH_MAX_DIRS, self._SEARCH_MAX_DEPTH, on_batch,
                    lambda: gen != self._search_gen)
            except (NotImplementedError, AttributeError):
                if gen == self._search_gen:
                    state['started'] = time.monotonic()
                    self._search_fallback_signal.emit(gen, state)
            except Exception as exc:
                if gen == self._search_gen:
                    self._search_finalize(gen, state, True)
                    self._error_signal.emit(str(exc))
        threading.Thread(target=run, name='ssh-search', daemon=True).start()

    def _search_step(self, gen, state):
        """提交队列里下一个目录的 listdir；队列空则收尾。

        经 queued signal 回到 UI 线程推进；submit 排到会话队尾，
        让导航/刷新有机会在两次目录读取之间执行。"""
        if gen != self._search_gen:
            return  # 已被新搜索 / 导航 / 断开取消
        queue = state['queue']
        if not queue:
            self._search_finalize(gen, state, state['truncated'])
            return
        if time.monotonic() - state['started'] >= 15:
            self._search_finalize(gen, state, True)
            return
        path, depth = queue.popleft()
        sess = state['sess']
        try:
            fut = self._submit_listing(sess, path, outdated=lambda: gen != self._search_gen)
        except Exception:
            self._search_finalize(gen, state, True)
            return
        fut.add_done_callback(
            lambda f: self._on_dir_listed(f, gen, depth, state))

    def _on_dir_listed(self, fut, gen, depth, state):
        """单个目录 listdir 完成（工作线程回调）：匹配 + 入队子目录，再推进链条。

        ThreadPoolExecutor 在工作线程里同步调用本回调；这里 submit 下一个目录后
        立即返回，由 executor 取队列里的下一个任务执行 —— 不是嵌套调用，无栈增长。"""
        if gen != self._search_gen:
            return  # 已取消：在途的这次结果直接丢弃
        try:
            entries = fut.result()
        except Exception:
            entries = []
            state['truncated'] = True
        state['dirs'] += 1
        results = state['results']
        queue = state['queue']
        tokens = state['tokens']
        show_hidden = state['show_hidden']
        truncated = False
        for e in entries:
            if not show_hidden and e.name.startswith('.'):
                continue  # 既不匹配也不深入隐藏项
            if name_matches_tokens(e.name, tokens):
                results.append(e)
                if len(results) >= self._SEARCH_MAX_RESULTS:
                    truncated = True
                    break
            if e.is_dir and not e.is_link:
                if (depth < self._SEARCH_MAX_DEPTH and
                        state['dirs'] + len(queue) < self._SEARCH_MAX_DIRS):
                    queue.append((e.path, depth + 1))
                else:
                    state['truncated'] = True
        if not truncated and state['dirs'] >= self._SEARCH_MAX_DIRS:
            truncated = True
        if truncated:
            self._search_finalize(gen, state, True)
        else:
            now = time.monotonic()
            if len(results) > state['published'] and (
                    not state['published'] or now - state['last_publish'] >= .15):
                state['published'] = len(results)
                state['last_publish'] = now
                self._search_result_signal.emit(gen, list(results), False, True)
            self._search_fallback_signal.emit(gen, state)

    def _search_finalize(self, gen, state, truncated):
        """收尾：把结果发回 UI 线程（仅当仍是当前搜索）。每条链恰好调用一次。"""
        if gen != self._search_gen:
            return
        self._search_result_signal.emit(gen, list(state['results']), truncated, False)

    def _on_search_results(self, gen: int, results: list, truncated: bool, searching: bool = False):
        """回到 UI 线程：把命中项填进结果列表。"""
        if gen != self._search_gen:
            return  # 过期结果
        selected = self._search_results.currentItem()
        selected_entry = selected.data(Qt.ItemDataRole.UserRole) if selected else None
        selected_paths = {e.path for e, _ in self._selected_file_entries()}
        scroll = self._search_results.verticalScrollBar().value()
        self._search_results.clear()
        if not results and not searching and not truncated:
            empty = QListWidgetItem(t("search.no_results"))
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self._search_results.addItem(empty)
            return
        root = self._current_path or "/"
        for e in sorted(results, key=lambda e: (not e.is_dir, e.path.lower())):
            icon = "📁  " if e.is_dir else "📄  "
            rel = e.path[len(root):].lstrip("/") if e.path.startswith(root) else e.path
            item = QListWidgetItem(icon + (rel or e.name))
            item.setData(Qt.ItemDataRole.UserRole, e)
            item.setToolTip(e.path)
            self._search_results.addItem(item)
            if selected_entry and selected_entry.path == e.path:
                self._search_results.setCurrentRow(
                    self._search_results.row(item), QItemSelectionModel.SelectionFlag.NoUpdate)
            item.setSelected(e.path in selected_paths)
        if searching:
            note = QListWidgetItem(t('search.searching'))
            note.setFlags(Qt.ItemFlag.NoItemFlags)
            self._search_results.addItem(note)

        if truncated:
            note = QListWidgetItem(t("search.incomplete", count=len(results)))
            note.setFlags(Qt.ItemFlag.NoItemFlags)
            self._search_results.addItem(note)
        self._search_results.verticalScrollBar().setValue(scroll)

    def _new_folder_from_result(self, entry):
        if self._session is None:
            return
        target = self._current_path
        if entry:
            target = entry.path if entry.is_dir else posixpath.dirname(entry.path) or "/"
        self._search_edit.clear()
        if target != self._current_path:
            self._current_path = target
            self._set_path_bar(target)
            self._populate_tree_root()
        self._tree.setFocus()
        self._new_folder_at(target, None)

    def _open_search_result(self, item: QListWidgetItem):
        """双击搜索结果：文件 → 打开；文件夹 → 进入该目录并退出搜索。"""
        e: RemoteEntry = item.data(Qt.ItemDataRole.UserRole)
        if not e:
            return
        if e.is_dir:
            self._search_edit.clear()  # 触发 _exit_search
            self._current_path = e.path
            self._set_path_bar(self._current_path)
            self._populate_tree_root()
        else:
            self._open_remote_file(e)

    def _on_up(self):
        if not self._current_path or self._current_path == "/":
            return
        parent = posixpath.dirname(self._current_path.rstrip("/")) or "/"
        self._current_path = parent
        self._set_path_bar(self._current_path)
        self._populate_tree_root()

    def _on_home(self):
        if self._session is None:
            return
        # 设过默认启动目录就回默认目录，否则回 SSH home —— 与连接时的行为保持一致
        default_dir = self._get_default_dir(self._session.host_config.alias)
        self._current_path = default_dir or self._session.home()
        self._set_path_bar(self._current_path)
        self._populate_tree_root()

    def _set_path_bar(self, path: str):
        """把路径框文字与面包屑同步成 path（完整路径在悬停提示里）。"""
        if self._path_edit.text() != path:
            self._path_edit.setText(path)
        self.breadcrumb.set_path(path)

    def _begin_path_edit(self):
        """双击面包屑 → 换成可编辑的路径框，全选好直接改。"""
        self.breadcrumb.hide()
        self._path_edit.setText(self._current_path or "")
        self._path_edit.show()
        self._path_edit.setFocus()
        self._path_edit.selectAll()

    def _end_path_edit(self):
        self._path_edit.hide()
        self.breadcrumb.show()

    def eventFilter(self, obj, event):        # noqa: N802 — Qt 回调
        """路径编辑框里按 Esc = 放弃编辑，退回面包屑。"""
        if (obj is getattr(self, '_path_edit', None)
                and event.type() == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Escape):
            self._end_path_edit()
            return True
        return super().eventFilter(obj, event)

    def _show_path_segment_menu(self, path: str, global_pos):
        """面包屑某一段（或空白处 = 当前目录）右键：书签 / 在此打开终端 / 复制路径。"""
        menu = self._build_path_segment_menu(path)
        menu.exec(global_pos)
        self._update_bookmark_btn_state()

    def _build_path_segment_menu(self, path: str) -> QMenu:
        menu = self._make_menu()
        if self._session is not None:
            host = self._session.host_config.alias
            if remote_bookmarks.is_bookmarked(host, path):
                act = QAction(t("remote.bookmark_remove", path=path), menu)
                act.triggered.connect(lambda checked=False, p=path: self._toggle_bookmark(p, add=False))
            else:
                act = QAction(t("remote.bookmark_add", path=path), menu)
                act.triggered.connect(lambda checked=False, p=path: self._toggle_bookmark(p, add=True))
            menu.addAction(act)
            act_term = QAction(t("remote.open_terminal_here"), menu)
            act_term.triggered.connect(lambda checked=False, p=path: self._open_terminal_at_path(p))
            menu.addAction(act_term)
            menu.addSeparator()
        act_copy = QAction(t("explorer.copy_path"), menu)
        act_copy.triggered.connect(lambda checked=False, p=path: QApplication.clipboard().setText(p))
        menu.addAction(act_copy)
        return menu

    def _on_path_edited(self):
        new_path = self._path_edit.text().strip() or "/"
        self._navigate_to_path(new_path)
        if self._path_edit.isVisible():
            self._end_path_edit()

    def _navigate_to_path(self, new_path: str):
        """跳到 new_path：先 stat 确认存在且是目录（是文件则直接打开）。"""
        if self._session is None:
            return
        sess = self._session
        # 先 stat 一下确认存在且是目录
        fut = sess.submit(sess.stat, new_path)

        def on_done(f):
            try:
                entry: RemoteEntry = f.result()
            except Exception as e:
                self._error_signal.emit(str(e))
                return
            self._stat_resolved.emit(entry, new_path)
        fut.add_done_callback(on_done)

    def _on_stat_resolved(self, entry: RemoteEntry, requested_path: str):
        if entry.is_dir:
            self._current_path = requested_path
        else:
            self._open_remote_file(entry)
        self._set_path_bar(self._current_path)
        self._populate_tree_root()

    # ---------- 文件操作 ----------

    def _make_menu(self) -> QMenu:
        """与本地 Explorer 一致：高亮当前 hover 的菜单项"""
        bg_medium = self.theme.get('bg_medium', '#16213e')
        text = self.theme.get('text', '#eaeaea')
        border = self.theme.get('border', '#3d3d5c')
        accent = self.theme.get('accent', '#667eea')
        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {bg_medium};
                color: {text};
                border: 1px solid {border};
                border-radius: 4px;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 6px 20px;
                border-radius: 3px;
            }}
            QMenu::item:selected {{
                background-color: {accent};
                color: white;
            }}
            QMenu::separator {{
                height: 1px;
                background-color: {border};
                margin: 4px 10px;
            }}
        """)
        return menu

    def _on_context_menu(self, pos):
        if self._session is None:
            return
        item = self._tree.itemAt(pos)
        entry: Optional[RemoteEntry] = item.data(0, _ROLE_ENTRY) if item is not None else None
        self._show_file_context_menu(entry, item)

    def _on_search_context_menu(self, pos):
        if self._session is None:
            return
        item = self._search_results.itemAt(pos)
        entry = item.data(Qt.ItemDataRole.UserRole) if item else None
        if entry is not None and not item.isSelected():
            self._search_results.clearSelection()
            self._search_results.setCurrentItem(item)
        # Search items are flat and can be replaced by a streaming update.
        # Pass entries by value; tree-only refresh/edit helpers receive None.
        self._show_file_context_menu(entry, None, search=True)

    @staticmethod
    def _tree_creation_target(entry, item):
        if entry.is_dir:
            return entry.path, item
        return posixpath.dirname(entry.path.rstrip("/")) or "/", item.parent()

    def _show_file_context_menu(self, entry, item, search=False):
        menu = self._make_menu()

        if entry is None:
            # 空白区域：新建 / 上传 / 终端 / 路径 / 粘贴 / 刷新（都作用在当前 path）
            cwd = self._current_path
            if not search:
                act_new_file = QAction(t("remote.new_file"), self)
                act_new_file.triggered.connect(lambda: self._new_file_at(cwd, None))
                menu.addAction(act_new_file)
                act_new_dir = QAction(t("remote.new_folder"), self)
                act_new_dir.triggered.connect(lambda: self._new_folder_at(cwd, None))
                menu.addAction(act_new_dir)

            act_upload = QAction(t("remote.upload"), self)
            act_upload.triggered.connect(lambda: self._upload_at(cwd, None))
            menu.addAction(act_upload)

            menu.addSeparator()

            act_term = QAction(t("remote.open_terminal_here"), self)
            act_term.triggered.connect(lambda: self._open_terminal_at_path(cwd))
            menu.addAction(act_term)

            act_copy_path = QAction(t("remote.copy_path"), self)
            act_copy_path.triggered.connect(lambda: QApplication.clipboard().setText(cwd))
            menu.addAction(act_copy_path)

            menu.addSeparator()

            if explorer_clipboard.has_pastable():
                act_paste = QAction(
                    t("remote.paste_with_label", label=explorer_clipboard.describe()), self,
                )
                act_paste.triggered.connect(lambda: self._clipboard_paste_into(cwd))
                menu.addAction(act_paste)
                menu.addSeparator()

            act_refresh = QAction(t("remote.refresh"), self)
            act_refresh.triggered.connect(self._on_refresh)
            menu.addAction(act_refresh)
            menu.exec(QCursor.pos())
            return

        if not entry.is_dir:
            act_open = QAction(t("remote.open_in_editor"), self)
            act_open.triggered.connect(lambda: self._open_remote_file(entry))
            menu.addAction(act_open)
            default_action = menu.addAction(t("remote.open_temp_copy"))
            default_action.triggered.connect(lambda: self._download_to_local(entry, open_after=True))
            # 文件没有自身目录，终端开在它所在的父目录
            file_dir = posixpath.dirname(entry.path.rstrip("/")) or "/"
            act_term = QAction(t("remote.open_terminal_here"), self)
            act_term.triggered.connect(lambda: self._open_terminal_at_path(file_dir))
            menu.addAction(act_term)
            menu.addSeparator()

        if entry.is_dir:
            if search:
                act_open = QAction(t('remote.open_directory'), self)
                act_open.triggered.connect(lambda: self._navigate_to_path(entry.path))
                menu.addAction(act_open)
            act_term = QAction(t("remote.open_terminal_here"), self)
            act_term.triggered.connect(lambda: self._open_terminal_here(entry))
            menu.addAction(act_term)

        if search:
            act_reveal = QAction(t('remote.open_containing_folder'), self)
            act_reveal.triggered.connect(lambda: self._navigate_to_path(
                posixpath.dirname(entry.path.rstrip('/')) or '/'))
            menu.addAction(act_reveal)

        # 与本地 Explorer 一致：目录内新建，文件旁新建。
        # 文件的 parent() 为 None 表示顶层；嵌套文件则刷新对应父节点，
        # 保证名称去重和创建后的原地重命名都作用在正确的同级条目上。
        if not search:
            target_dir, target_item = self._tree_creation_target(entry, item)
            act_new_file = QAction(t("remote.new_file"), self)
            act_new_file.triggered.connect(
                lambda: self._new_file_at(target_dir, target_item))
            menu.addAction(act_new_file)
            act_new_dir = QAction(t("remote.new_folder"), self)
            act_new_dir.triggered.connect(
                lambda: self._new_folder_at(target_dir, target_item))
            menu.addAction(act_new_dir)
            if entry.is_dir:
                parent_path = posixpath.dirname(entry.path.rstrip("/")) or "/"
                parent_item = item.parent()
                menu.addAction(t("explorer.new_sibling_folder"),
                               lambda: self._new_folder_at(parent_path, parent_item))

        if entry.is_dir:
            act_upload = QAction(t("remote.upload"), self)
            act_upload.triggered.connect(lambda: self._upload_into(entry, item))
            menu.addAction(act_upload)
        menu.addSeparator()

        # 跨面板复制 / 粘贴
        act_copy = QAction(t("remote.copy"), self)
        # 选中里若包含右键项则按选中复制；否则只复制右键项
        act_copy.triggered.connect(lambda: self._clipboard_copy_selection(entry))
        menu.addAction(act_copy)

        if explorer_clipboard.has_pastable():
            # 文件项目 → 粘贴到其父目录；目录项目 → 粘贴到它里面
            paste_dir = entry.path if entry.is_dir else (
                posixpath.dirname(entry.path.rstrip("/")) or "/"
            )
            act_paste = QAction(
                t("remote.paste_with_label", label=explorer_clipboard.describe()), self,
            )
            act_paste.triggered.connect(lambda: self._clipboard_paste_into(paste_dir))
            menu.addAction(act_paste)
        menu.addSeparator()

        act_rename = QAction(t("remote.rename"), self)
        act_rename.triggered.connect(lambda: self._rename_entry(entry, item))
        menu.addAction(act_rename)

        # 删除：右键项在选中里 → 批量删整批选中；否则只删该项
        delete_targets = self._selection_entries_including(entry, item)
        act_delete = QAction(t("remote.delete"), self)
        # triggered 会发出 checked(bool)，用第一个形参吃掉它，否则 targets 会被 False 覆盖
        act_delete.triggered.connect(
            lambda checked=False, targets=delete_targets: self._delete_entries(targets)
        )
        menu.addAction(act_delete)

        # 下载到本地：右键项在选中里 → 批量保存到一个目录；否则单文件另存为
        download_targets = self._selection_entries_including(entry, item)
        # 当 anchor 在选中里时是整批；否则只有 anchor 自己
        if len(download_targets) > 1 or entry.is_dir:
            act_download = QAction(t("remote.download"), self)
            act_download.triggered.connect(
                lambda checked=False, targets=download_targets: self._download_entries_to_local(targets)
            )
            menu.addAction(act_download)
        elif not entry.is_dir:
            act_download = QAction(t("remote.download"), self)
            act_download.triggered.connect(lambda: self._download_to_local(entry))
            menu.addAction(act_download)

        menu.addSeparator()
        act_copy_path = QAction(t("remote.copy_path"), self)
        act_copy_path.triggered.connect(lambda: QApplication.clipboard().setText(entry.path))
        menu.addAction(act_copy_path)

        if search:
            act_refresh = QAction(t('remote.refresh'), self)
            act_refresh.triggered.connect(self._on_refresh)
            menu.addAction(act_refresh)

        menu.exec(QCursor.pos())

    # ---------- 跨面板复制 / 粘贴 ----------

    def _selected_file_entries(self):
        """Read only the active view; status rows never represent files.

        The optional item is always a tree item, usable by subtree refreshes.
        Search rows use None because streaming updates can destroy them.
        """
        if not self._search_results.isHidden():
            return [(entry, None) for item in self._search_results.selectedItems()
                    if (entry := item.data(Qt.ItemDataRole.UserRole)) is not None]
        return [(entry, item) for item in self._tree.selectedItems()
                if (entry := item.data(0, _ROLE_ENTRY)) is not None]

    def _paste_via_shortcut(self):
        """Cmd+V：粘贴到当前选中目录（或当前路径）"""
        if self._session is None:
            return
        target = None
        for e, _ in self._selected_file_entries():
            target = e.path if e.is_dir else (
                posixpath.dirname(e.path.rstrip("/")) or "/"
            )
            break
        if not target:
            target = self._current_path or "/"
        self._clipboard_paste_into(target)

    def _clipboard_copy_selection(self, fallback_entry: Optional[RemoteEntry] = None):
        """把当前选中的远程文件 / 目录放入跨面板剪贴板。

        Cmd+C 立刻给反馈（内部剪贴板 + 系统文字），同时在后台把选中项
        下载到临时目录（文件直接下，目录递归下），全部就绪后把系统剪贴板
        替换成本地文件 URL —— 这样用户切到 Finder / Slack / Notes 等任意应用
        Cmd+V 都能直接拿到真实文件 / 文件夹。
        """
        if self._session is None:
            return
        sess = self._session
        host_alias = sess.host_config.alias
        selected_entries = [e for e, _ in self._selected_file_entries()]

        if fallback_entry is not None and all(
                e.path != fallback_entry.path for e in selected_entries):
            entries = [fallback_entry]
        else:
            entries = selected_entries

        entries = list({entry.path: entry for entry in entries}.values())
        if not entries:
            return
        payload = [("remote", host_alias, entry.path, sess) for entry in entries]
        text_snapshot = "\n".join(entry.path for entry in entries)
        token = uuid.uuid4().hex
        mime = QMimeData()
        mime.setText(text_snapshot)
        mime.setData(_REMOTE_COPY_MIME, token.encode("ascii"))
        QApplication.clipboard().setMimeData(mime)
        explorer_clipboard.set_items(payload)
        self._clipboard_stage_token = token
        self._begin_clipboard_staging(sess, entries, text_snapshot, token)

    def _begin_clipboard_staging(self, sess, entries, text_snapshot, token):
        has_folder = any(entry.is_dir for entry in entries)

        def progress_text(count):
            if has_folder:
                return t("remote.clipboard_preparing_files", done=count)
            return t("remote.clipboard_preparing", done=count, total=len(entries))

        self._subtitle_label.setText(progress_text(0))

        def check_active():
            if sip.isdeleted(self) or self._session is not sess or self._clipboard_stage_token != token:
                raise CancelledError()

        def prepare():
            check_active()
            directory = tempfile.mkdtemp(prefix="copy-", dir=_remote_cache_root())
            paths = []
            count = 0
            last_tick = 0.0

            def on_file():
                nonlocal count, last_tick
                check_active()
                count += 1
                now = time.monotonic()
                if now - last_tick >= 0.1 and not sip.isdeleted(self):
                    last_tick = now
                    self._clipboard_stage_tick.emit(token, sess, progress_text(count))

            try:
                for index, entry in enumerate(entries):
                    # Separate parents preserve basenames for same-named search results.
                    check_active()
                    parent = os.path.join(directory, str(index))
                    os.mkdir(parent)
                    dest = explorer_common.local_download_path(parent, entry.name)
                    if entry.is_dir:
                        explorer_common.download_directory_contents(sess, entry.path, dest, on_file=on_file)
                    else:
                        sess.download(entry.path, dest)
                        on_file()
                    paths.append(dest)
            except Exception as exc:
                shutil.rmtree(directory, ignore_errors=True)
                raise RuntimeError(f"{entry.path}: {str(exc) or type(exc).__name__}") from exc
            return directory, paths

        def on_done(future):
            snapshot = None
            error = ""
            try:
                snapshot = _ClipboardSnapshot(*future.result())
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            if not sip.isdeleted(self):
                self._clipboard_stage_finalize.emit(token, sess, text_snapshot, snapshot, error)
            elif snapshot is not None:
                snapshot.discard()

        try:
            sess.submit(prepare).add_done_callback(on_done)
        except Exception as exc:
            self._on_clipboard_stage_finalize(token, sess, text_snapshot, None,
                                              str(exc) or type(exc).__name__)

    def _on_clipboard_stage_tick(self, token, sess, message):
        if self._clipboard_stage_token == token and self._session is sess:
            self._subtitle_label.setText(message)

    def _on_clipboard_stage_finalize(self, token, sess, text_snapshot, snapshot, error):
        if self._clipboard_stage_token == token and self._session is sess:
            self._clipboard_stage_token = None
            self._subtitle_label.setText(sess.host_config.alias)
            current = QApplication.clipboard().mimeData()
            if current is not None and bytes(current.data(_REMOTE_COPY_MIME)) == token.encode("ascii"):
                if error:
                    self._error_signal.emit(error)
                else:
                    snapshot.publish(text_snapshot)
                return
        if snapshot is not None:
            snapshot.discard()

    def _retry_clipboard_paste(self, sess, target_dir, items, rows):
        current = self._session
        if not _same_remote_host(current, sess):
            self._toast_error(t('remote.session_lost'))
            return False
        if self._active_transfer_job() is not None:
            self._reopen_transfer_job()
            return False
        current.invalidate_cache(target_dir)
        retry_items = []
        for row in rows:
            item = items[row]
            if item[0] == 'remote' and item[3] is sess:
                item = (*item[:3], current)
            retry_items.append(item)
        self._clipboard_paste_into(target_dir, items=retry_items)
        return True

    def _clipboard_paste_into(self, target_dir: str, *, items=None):
        """把跨面板剪贴板里的项目粘贴到当前远端 target_dir。

        语义（和本地 Explorer 一致）：
        - 源 = 目标同目录（同一 SSH 会话且同 dir）→ 自动加 "(N)" 尾缀，不弹窗。
        - 跨目录 / 跨主机 / 本地→远端 冲突 → 弹一次三选一对话框，可"应用到剩余"。
        """
        if self._session is None:
            return
        if self._active_transfer_job() is not None:
            self._reopen_transfer_job()
            return
        items = list(explorer_clipboard.effective_items() if items is None else items)
        if not items or not target_dir:
            return
        sess = self._session

        def retry_failed(rows):
            return self._retry_clipboard_paste(sess, target_dir, items, rows)

        errors: list[str] = []
        sticky_decision: Optional[str] = None
        cancel_all = False

        # 一批粘贴 = 一个统一窗口：每个条目一行（等待 / 进行中 / 完成 / 失败），
        # 而不是逐条目、逐阶段各弹一个进度框闪个不停。窗口要先于任何远端调用
        # 建好，连预拉目录清单那一步的等待也画在同一个窗口里。
        job = self._begin_transfer_job(
            [self._clipboard_item_name(it) for it in items],
            header=ProgressText("remote.pasting_progress", dst=target_dir),
            title=ProgressText("remote.title"), retry_failed=retry_failed)

        try:
            existing_entries = self._remote_listing_entries(sess, target_dir)
        except (CancelledError, TransferCancelledError):
            self._end_transfer_job(job)
            return
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            for row in range(len(items)):
                self._finish_job_row(job, row, reason)
            if not self._end_transfer_job(job) and not sip.isdeleted(self):
                self._toast_error(reason)
            return
        existing = set(existing_entries)

        def remote_name_exists(name: str) -> bool:
            return name in existing

        # 本地 → 远端的普通文件先攒成一批，冲突全部解析完后一次性提交，
        # 共用一个整体字节进度框（多文件粘贴不再一个文件弹一个进度）。
        # 目录仍走 _upload_local_dir：tar 快路径本身就是单一整体进度。
        pending_files = []
        pending_names = set()

        def flush_pending():
            if pending_files:
                errors.extend(self._paste_local_files(sess, target_dir, pending_files, job))
                pending_files.clear()
            pending_names.clear()

        for row, it in enumerate(items):
            if self._session is not sess or cancel_all or (job is not None and job.was_canceled()):
                cancel_all = True
                break
            request = job.task_cancellation(row) if job is not None else None
            if request is not None and request.cancelled():
                job.finish_cancelled_row(row)
                continue
            kind = it[0]
            if job is not None:
                # Resolve the destination conflict before starting the transfer.
                job.set_active_rows([row], detail=ProgressText("transfer.state_checking"))
            try:
                item_name = (os.path.basename(it[1].rstrip('/')) if kind == 'local'
                             else posixpath.basename(it[2].rstrip('/')) if kind == 'remote' else None)
                if item_name in pending_names:
                    flush_pending()
                    existing_entries = self._remote_listing_entries(sess, target_dir)
                    existing = set(existing_entries)
                same_folder = False
                if kind == "remote":
                    _, host_alias, remote_src, src_sess = it
                    if src_sess is None or not src_sess.is_connected():
                        errors.append(f"{remote_src}: {t('remote.session_lost')}")
                        self._finish_job_row(job, row, t("remote.session_lost"))
                        continue
                    name = item_name or host_alias
                    src_dir = posixpath.dirname(remote_src.rstrip("/")) or "/"
                    same_folder = src_sess is sess and src_dir == target_dir
                elif kind == "local":
                    src = it[1]
                    name = item_name
                    is_directory = os.path.isdir(src) and not os.path.islink(src)
                else:
                    reason = f"Unknown clipboard item: {it!r}"
                    errors.append(reason)
                    self._finish_job_row(job, row, reason)
                    continue

                # All sources share one conflict policy. Same-folder copies always
                # get a new name and never consume a sticky overwrite decision.
                overwrite = False
                keep_both = same_folder
                if not same_folder and remote_name_exists(name):
                    decision = self._resolve_paste_conflict(name, sticky_decision)
                    if request is not None and request.cancelled():
                        raise TransferCancelledError()
                    if decision is None:
                        cancel_all = True
                        break
                    action, sticky = decision
                    if sticky:
                        sticky_decision = action
                    if action == "skip":
                        self._skip_job_row(job, row)
                        continue
                    overwrite = action == "overwrite"
                    keep_both = not overwrite
                if keep_both and remote_name_exists(name):
                    name = self._next_remote_copy_name(name, remote_name_exists)
                dst = posixpath.join(target_dir, name)
                if kind == "local":
                    previous = existing_entries.get(name) if overwrite else None
                    if is_directory:
                        self._replace_remote_entry(sess, src, dst, True, request=request,
                                                   previous=previous, keep_both=keep_both)
                        self._finish_job_row(job, row)
                    else:
                        # 攒到最后一批传：这会儿只是排队，退回「等待中」，
                        # 真轮到它传时 _upload_pairs 再标进行中
                        pending_files.append((src, dst, row, keep_both, previous))
                        pending_names.add(name)
                        if job is not None:
                            job.requeue_row(row)
                    existing.add(name)

                else:
                    # 走临时文件中转：远程源 → 本地 temp → 远程目标
                    if request is None and not overwrite:
                        self._remote_to_remote(src_sess, sess, remote_src, dst)
                    else:
                        self._remote_to_remote(src_sess, sess, remote_src, dst, request=request,
                                               overwrite=overwrite, previous=existing_entries.get(name),
                                               keep_both=keep_both)
                    existing.add(name)
                    self._finish_job_row(job, row)
            except (TransferCancelledError, CancelledError):
                if job is not None:
                    job.finish_cancelled_row(row)
            except Exception as e:
                reason = str(e) or type(e).__name__
                errors.append(f"{it}: {reason}")
                self._finish_job_row(job, row, reason)

        # 批量上传攒下的本地文件：单 worker 线程串行执行，所有文件共用一个
        # live 字节计数，进度框显示「已完成文件累计 + 当前文件已传字节」
        if not cancel_all and self._session is sess and (job is None or not job.was_canceled()):
            flush_pending()

        failures = self._end_transfer_job(job)
        # 失败已经逐行写在统一窗口里了，就不再叠一个弹窗；没有窗口
        # （单条目粘贴）或映射不上的错误仍照旧弹出来
        if errors and not failures:
            QMessageBox.warning(self, t("remote.op_failed_title"), "\n".join(errors))
        if self._session is not sess:
            return
        # Keep search results active even when pasting into a nested match.
        if not self._search_results.isHidden():
            self._refresh_current_view()
        elif target_dir == self._current_path:
            self._populate_tree_root()
        else:
            # 找到对应的树节点刷新；找不到就重刷整棵树
            self._refresh_subtree_by_path(target_dir)

    def _remote_listing_entries(self, sess: SSHSession, path: str) -> dict:
        """Check paste conflicts against a fresh listing from the destination."""
        entries = self._wait_transfer(sess, sess.listdir, path, False,
                                      label=ProgressText('remote.pasting_progress', dst=path))
        return {entry.name: entry for entry in entries}

    @staticmethod
    def _next_remote_copy_name(name, exists):
        # SFTP does not expose NAME_MAX. Use the common byte limit, or the
        # length of the existing name if the filesystem already accepts more.
        limit = max(255, len(name.encode('utf-8')))
        return explorer_clipboard.next_free_name(name, exists, max_utf8_bytes=limit)

    def _resolve_paste_conflict(self, name: str, sticky: Optional[str]):
        """跨目录/跨主机冲突时的三选一对话框（收敛到 explorer_common 单点维护）。"""
        return explorer_common.resolve_paste_conflict(self, name, sticky)

    def _refresh_subtree_by_path(self, path: str):
        """如果 tree 顶层有 path 对应的目录项，把它重刷一下；否则刷整棵树"""
        for i in range(self._tree.topLevelItemCount()):
            it = self._tree.topLevelItem(i)
            entry: RemoteEntry = it.data(0, _ROLE_ENTRY)
            if entry and entry.is_dir and entry.path == path:
                self._reload_subtree(it, path)
                return
        self._populate_tree_root()

    def _prepare_upload(self, prepare, *, request=None):
        """Wait for cancellable local filesystem work without blocking Qt."""
        preparation = TransferCancellation()
        job = self._active_transfer_job()
        session = self._session
        label = ProgressText('transfer.state_preparing')
        dialog = None
        if job is None:
            dialog = FileProgressDialog(label, 0, self)
            dialog.setWindowModality(Qt.WindowModality.NonModal)
            dialog.setMinimumDuration(300)
            dialog.canceled.connect(preparation.cancel)
            dialog.setValue(0)
        else:
            job.set_stage(label)
            job.canceled.connect(preparation.cancel)

        future = _upload_preparation.submit(preparation.wrap(prepare))
        loop = QEventLoop()
        timer = QTimer()

        def check():
            if (sip.isdeleted(self) or self._session is not session
                    or (job is not None and (sip.isdeleted(job) or job.was_canceled()))
                    or (request is not None and request.cancelled())):
                preparation.cancel()
            if preparation.cancelled() or future.done():
                loop.quit()

        timer.setInterval(25)
        timer.timeout.connect(check)
        try:
            check()
            if not preparation.cancelled() and not future.done():
                timer.start()
                loop.exec()
            if preparation.cancelled():
                future.cancel()
                raise TransferCancelledError()
            return future.result()
        finally:
            timer.stop()
            if job is not None and not sip.isdeleted(job):
                job.canceled.disconnect(preparation.cancel)
            if dialog is not None and not sip.isdeleted(dialog):
                dialog.close()
                dialog.deleteLater()

    def _upload_local_dir(self, sess: SSHSession, local_dir: str, remote_dir: str,
                          *, request=None, prefer_tar=True):
        """Stream a directory or use a prepared SFTP plan on servers without tar."""
        label = ProgressText('remote.pasting_progress', dst=remote_dir)
        has_tar = prefer_tar and self._remote_supports_tar(sess)
        total, entries = self._prepare_upload(
            lambda: _scan_upload_tree(local_dir, collect=not has_tar), request=request)
        live = {'bytes': 0}
        if has_tar:
            def upload_dir_tar(*args):
                # Once a directory enters the tar stream, finish it before stopping.
                if request is not None and request.cancelled():
                    raise TransferCancelledError()
                return sess.upload_dir_tar(*args)

            job = self._active_transfer_job()
            if job is not None:
                job.allow_cancel_running(False)
            try:
                self._wait_transfer(sess, upload_dir_tar, local_dir, remote_dir,
                                    total, self._make_live_progress_cb(live), label=label,
                                    sizes=[total], live=live)
            finally:
                if job is not None and not sip.isdeleted(job):
                    job.allow_cancel_running(True)
            return

        def upload_directory():
            uploaded = 0
            sess.mkdir(remote_dir)
            for local, relative, size in entries:
                check_transfer_cancelled()
                remote = posixpath.join(remote_dir, *relative.split(os.sep))
                if local is None:
                    sess.mkdir(remote)
                else:
                    def progress(done, _total):
                        live['bytes'] = uploaded + done

                    sess.upload_with_progress(local, remote, progress)
                    uploaded += size

        self._wait_transfer(sess, upload_directory, label=label, request=request,
                            sizes=[total], live=live)

    def _remote_to_remote(self, src_sess: SSHSession, dst_sess: SSHSession, src_path: str,
                          dst_path: str, *, request=None, overwrite=False, previous=None, keep_both=False):
        """Copy through a private local directory, with one cancellation request for both legs."""
        label = ProgressText("remote.pasting_progress", dst=dst_path)
        entry = self._wait_transfer(src_sess, src_sess.stat, src_path, label=label, request=request)
        with tempfile.TemporaryDirectory(prefix="smart_terminal_paste_") as directory:
            local = os.path.join(directory, os.path.basename(src_path.rstrip("/")) or "item")
            if entry.is_dir:
                self._wait_transfer(src_sess, explorer_common.download_staged_entry,
                                    src_sess, entry, local, label=label, request=request)
            else:
                self._wait_transfer(src_sess, src_sess.download, src_path, local,
                                    label=label, request=request)
            if request is not None and request.cancelled():
                raise TransferCancelledError()
            self._replace_remote_entry(dst_sess, local, dst_path, entry.is_dir, request=request,
                                       previous=previous if overwrite else None, keep_both=keep_both)

    def _upload_local_file(self, session, local, destination, *, request=None):
        live = {'bytes': 0}
        self._wait_transfer(session, session.upload_with_progress, local, destination,
                            self._make_live_progress_cb(live),
                            label=ProgressText('remote.pasting_progress', dst=destination),
                            request=request, sizes=[_upload_size(local)], live=live)

    @contextmanager
    def _remote_paste_stage(self, session, parent, label, *, request=None):
        def reserve():
            return session.create_unique(parent, f'.stellar-replace-{uuid.uuid4().hex}', True, mode=0o700)

        stage = self._wait_transfer(session, reserve, label=label, request=request)
        recovery = {'keep': False}
        try:
            yield stage, recovery
        finally:
            if not recovery['keep']:
                try:
                    self._wait_transfer(session, session.remove_tree, stage, label=label, cancellable=False)
                except Exception:
                    logger.warning('Remote paste staging cleanup failed for %s', stage, exc_info=True)

    @staticmethod
    def _publish_new_remote_entry(session, incoming, destination, keep_both):
        try:
            session.rename(incoming, destination)
            return
        except FileExistsError:
            if not keep_both:
                raise

        parent, name = posixpath.split(destination)
        stem, extension, number = explorer_clipboard.copy_name_parts(name)
        limit = max(255, len(name.encode('utf-8')))
        for index in range(number, 10_000):
            target = posixpath.join(parent, explorer_clipboard.numbered_copy_name(
                stem, extension, index, max_utf8_bytes=limit))
            try:
                session.rename(incoming, target)
                return
            except FileExistsError:
                continue
        raise FileExistsError(destination)

    def _replace_remote_entry(self, session, local, destination, is_directory, *, request=None,
                              previous=None, keep_both=False):
        """Publish a completed file or directory from a private sibling directory."""
        label = ProgressText('remote.pasting_progress', dst=destination)
        parent = posixpath.dirname(destination) or '/'
        job = self._active_transfer_job()
        with self._remote_paste_stage(session, parent, label, request=request) as (stage, recovery):
            incoming = posixpath.join(stage, 'incoming')
            if is_directory:
                self._upload_local_dir(session, local, incoming, request=request)
            else:
                self._upload_local_file(session, local, incoming, request=request)

            def publish():
                if (request is not None and request.cancelled()) or (job is not None and job.was_canceled()):
                    raise TransferCancelledError()
                if previous is not None:
                    self._publish_remote_replacement(session, incoming, destination,
                                                     posixpath.join(stage, 'previous'), previous, recovery)
                else:
                    self._publish_new_remote_entry(session, incoming, destination, keep_both)

            self._wait_transfer(session, publish, label=label, cancellable=False)

    @staticmethod
    def _publish_remote_replacement(session, incoming, destination, previous, expected, recovery):
        keep_other_backups = recovery['keep']
        recovery['keep'] = True  # A lost reply can hide a successful rename.
        try:
            session.rename(destination, previous)
        except (FileNotFoundError, FileExistsError, PermissionError):
            recovery['keep'] = keep_other_backups
            raise
        except Exception as exc:
            raise RuntimeError(f'{exc}\n{posixpath.dirname(previous)}') from exc
        try:
            current = session.stat(previous, follow_symlinks=False)
            fields = ('is_dir', 'is_link', 'size', 'mtime')
            if any(getattr(current, field) != getattr(expected, field, getattr(current, field))
                   for field in fields):
                raise RuntimeError(t('remote.paste_destination_changed', name=posixpath.basename(destination)))
            session.copy_regular_file_mode(previous, incoming)
            session.rename(incoming, destination)
        except Exception:
            try:
                session.rename(previous, destination)
            except Exception as rollback:
                raise RuntimeError(t('remote.download_restore_failed', target=destination,
                                     backup=previous, error=str(rollback))) from rollback
            recovery['keep'] = keep_other_backups
            raise
        recovery['keep'] = keep_other_backups

    def _paste_local_files(self, session, target, items, job):
        """Upload one batch, then publish each completed file with its conflict policy."""
        label = ProgressText('remote.pasting_progress', dst=target)
        rows = [item[2] for item in items]
        requests = [job.task_cancellation(row) if job is not None else None for row in rows]
        errors = []
        try:
            with self._remote_paste_stage(session, target, label) as (stage, recovery):
                upload_dir = posixpath.join(stage, 'incoming')
                self._wait_transfer(session, session.mkdir, upload_dir, label=label)
                pairs = [(local, posixpath.join(upload_dir, posixpath.basename(destination)))
                         for local, destination, _, _, _ in items]
                ready = []
                errors.extend(self._upload_pairs(session, pairs, upload_dir, rows=rows, ready=ready))

                def publish():
                    result = []
                    for index in ready:
                        request = requests[index]
                        if ((job is not None and job.was_canceled())
                                or (request is not None and request.cancelled())):
                            result.append((index, False, None))
                            continue
                        _, destination, _, keep_both, previous = items[index]
                        try:
                            incoming = pairs[index][1]
                            if previous is not None:
                                backup = posixpath.join(stage, f'previous-{index}')
                                self._publish_remote_replacement(session, incoming, destination,
                                                                 backup, previous, recovery)
                            else:
                                self._publish_new_remote_entry(session, incoming, destination, keep_both)
                        except Exception as exc:
                            result.append((index, True, str(exc) or type(exc).__name__))
                        else:
                            result.append((index, True, None))
                    return result

                if ready:
                    for index, published, error in self._wait_transfer(session, publish, label=label,
                                                                      cancellable=False):
                        row = rows[index]
                        if error:
                            errors.append(error)
                        if job is not None and not sip.isdeleted(job):
                            if published:
                                job.finish_row(row, error)
                            else:
                                job.finish_cancelled_row(row)
        except (CancelledError, TransferCancelledError):
            return errors
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            errors.append(reason)
            if job is not None and not sip.isdeleted(job):
                job.finish_rows(rows, dict.fromkeys(rows, reason))
        return errors

    def _open_remote_file(self, entry: RemoteEntry):
        """打开远端文件 —— 流式下载到本地临时文件，带进度，自动缓存。

        与 VS Code 一致的关键点：
        - 不把整文件塞内存（之前 read_file 是 bytes → 信号 → UI 写盘，5MB 硬上限）
        - 本地缓存命中（size + mtime 都匹配）直接打开，秒开
        - 缓存未命中时显示 X.X MB / Y.Y MB 进度文案
        """
        if self._session is None:
            return
        sess = self._session
        host_alias = sess.host_config.alias

        # 下载到 私有缓存根 / host_alias / ...remote_path
        local_path = _editor_cache_path(host_alias, entry.path, entry.name)
        if explorer_common.editor_can_display(local_path):
            self.latest_editor_open = local_path

        self.file_sync.prepare_async(
            local_path, host_alias, entry.path, sess,
            lambda: RemoteExplorerPanel._open_prepared_remote_file(
                self, entry, local_path, sess, host_alias),
            request_key=(id(self), 'open'))

    def _open_prepared_remote_file(self, entry, local_path, sess, host_alias):
        if self.file_sync.pending(local_path) and os.path.isfile(local_path):
            self._open_session_map[local_path] = sess
            self._file_ready.emit(host_alias, entry.path, local_path)
            return

        # 缓存命中判定：本地存在 + 文件大小 + mtime 都和 entry 匹配 → 直接复用
        try:
            if (os.path.isfile(local_path)
                    and entry.size
                    and os.path.getsize(local_path) == entry.size
                    and entry.mtime
                    and abs(os.path.getmtime(local_path) - float(entry.mtime)) < 1.0):
                self._open_temp_map[local_path] = (host_alias, entry.path)
                self._open_session_map[local_path] = sess
                self._file_ready.emit(host_alias, entry.path, local_path)
                return
        except OSError:
            pass  # stat 失败就当未命中

        remote_path = entry.path
        size_hint = entry.size or 0
        # 立刻给用户视觉反馈，免得点完看不出动静
        self._subtitle_label.setText(
            t("remote.downloading", name=entry.name, done=self._fmt_size(0),
              total=self._fmt_size(size_hint)) if size_hint
            else t("remote.downloading_unknown", name=entry.name)
        )
        self._last_progress_emit_ts = 0.0
        fut = sess.submit(sess.download_with_progress, remote_path, local_path,
                          self._make_progress_cb(remote_path, sess))

        def on_done(f):
            try:
                attr = f.result()
            except Exception as e:
                self.file_sync.release_requested.emit(local_path)
                self._error_signal.emit(str(e))
                # 还原 subtitle
                self._download_progress.emit(remote_path, -1, -1, sess)
                return
            # 把本地 mtime 同步成远端的 mtime —— 下次再开同一文件可以走缓存秒开
            try:
                if attr is not None and attr.st_mtime:
                    os.utime(local_path, (float(attr.st_mtime), float(attr.st_mtime)))
            except OSError:
                logger.debug("_open_remote_file: sync mtime failed", exc_info=True)
            self._open_session_map[local_path] = sess
            self._file_ready.emit(host_alias, remote_path, local_path)
        fut.add_done_callback(on_done)

    def _make_progress_cb(self, remote_path: str, session):
        """构造给 paramiko 的字节级进度回调（worker 线程触发，节流后发信号回 UI）。"""
        def progress_cb(done, total):
            # paramiko 在 worker 线程调用 —— 节流后通过信号回 UI 线程
            if sip.isdeleted(self):
                return
            now = time.monotonic()
            # 350ms 节流（~3Hz）：肉眼看着仍流畅，但 setText 不会高频触发
            # 任何 layout 重算，避免给用户"窗口一直在抖"的错觉。
            if now - self._last_progress_emit_ts < 0.35 and done < total:
                return
            self._last_progress_emit_ts = now
            self._download_progress.emit(remote_path, done, total, session)
        return progress_cb

    @staticmethod
    def _make_live_progress_cb(live: dict):
        """构造给 upload_with_progress 的字节级回调（worker 线程触发）。

        只往共享 dict 写一个 int（GIL 保证原子），不碰任何 UI / 信号；
        主线程的轮询 timer（_wait_future_with_progress / _handle_drop_upload）
        负责读出来展示。批量上传在单 worker 线程上串行执行，所以多个文件
        共用同一个 live 计数也不会互相踩。"""
        def cb(bytes_done, _bytes_total):
            live["bytes"] = bytes_done
        return cb

    def _on_download_progress(self, remote_path: str, done: int, total: int, session):
        """节流后的下载进度更新 —— 写到 subtitle 标签上（含速率/剩余时间）"""
        if session is not self._session:
            return
        # 传输本身算活动：几小时的大文件下载期间用户可能一次都不点面板，
        # 空闲看门狗不能把正在传数据的主连接掐掉
        self._touch_activity()
        if done < 0:
            # 出错/收尾信号：还原 subtitle
            sess = self._session
            self._subtitle_label.setText(sess.host_config.alias if sess else "")
            self._dl_rate.reset()
            return
        name = posixpath.basename(remote_path)
        # 按 remote_path 维护滑动窗口；批量传输切换文件时自动重置 → 按当前文件显示
        self._dl_rate.update(remote_path, done)
        if total > 0:
            text = t("remote.downloading", name=name,
                     done=self._fmt_size(done), total=self._fmt_size(total))
            if done < total:
                stats = self._transfer_stats_text(self._dl_rate, done, total)
                if stats:
                    text += f" · {stats}"
        else:
            text = t("remote.downloading_unknown", name=name)
            rate = self._dl_rate.rate()
            if rate > 0:
                text += f" · {self._fmt_rate(rate)}"
        self._subtitle_label.setText(text)

    def _on_file_ready(self, host_alias: str, remote_path: str, local_path: str):
        """流式下载完成（或缓存命中）→ 通知主窗口在编辑器/预览里打开"""
        # 还原 subtitle 显示
        sess = self._session
        if sess is not None:
            self._subtitle_label.setText(sess.host_config.alias)
        self._open_temp_map[local_path] = (host_alias, remote_path)
        # 用发起下载时的 session，而不是当前 self._session（期间可能已切换/断开）
        sess_for_open = self._open_session_map.pop(local_path, self._session)
        if not explorer_common.editor_can_display(local_path):
            # 编辑器展示不了的格式（xlsx 等二进制）→ 系统默认应用打开临时
            # 文件。只读查看语义：系统程序里的改动不会回传远端。
            QDesktopServices.openUrl(QUrl.fromLocalFile(local_path))
            self.file_sync.unregister(local_path)
            return
        self.file_open_requested.emit(host_alias, remote_path, local_path, sess_for_open)

    def _on_file_downloaded(self, host_alias: str, remote_path: str,
                              local_path: str, data: bytes):
        try:
            with open(local_path, "wb") as fh:
                fh.write(data)
        except Exception as e:
            self._toast_error(str(e))
            return
        self._open_temp_map[local_path] = (host_alias, remote_path)
        # 用发起下载时的 session，而不是当前 self._session（期间可能已切换/断开）
        sess_for_open = self._open_session_map.pop(local_path, self._session)
        if not explorer_common.editor_can_display(local_path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(local_path))
            self.file_sync.unregister(local_path)
            return
        self.file_open_requested.emit(host_alias, remote_path, local_path, sess_for_open)

    def _forget_remote_mapping(self, path):
        self._open_temp_map.pop(path, None)
        self._open_session_map.pop(path, None)

    def _on_preparation_failed(self, path, error):
        self._toast_error(error)

    def remote_mapping_for(self, local_path: str) -> Optional[tuple[str, str]]:
        """主窗口的编辑器保存时调，查 local_path 对应哪个 (host_alias, remote_path)"""
        return self._open_temp_map.get(local_path)

    def _editor_session_for(self, host_alias, original):
        current = self._session
        if current is not None and current.host_config.alias == host_alias:
            return current
        return original

    def upload_after_save(self, local_path: str, data=None):
        """Keep a stable snapshot until its remote upload succeeds."""
        self.file_sync.save(local_path, data)

    def _new_file_at(self, parent_path: str, parent_item: Optional[QTreeWidgetItem]):
        self._create_remote_entry(parent_path, parent_item, "untitled", False)

    def _new_folder_at(self, parent_path: str, parent_item: Optional[QTreeWidgetItem]):
        self._create_remote_entry(parent_path, parent_item, t("explorer.default_folder_name"), True)

    def _create_remote_entry(self, parent_path, parent_item, base, directory):
        session = self._session
        if session is not None:
            self._submit_and_refresh(session, session.create_unique, (parent_path, base, directory),
                                     parent_item, parent_path, edit_created=True)

    def _maybe_start_pending_edit(self):
        """populate（_apply_top_level / _apply_children）之后调用：若刚新建的条目
        已经进树，则选中并打开原地重命名编辑框。"""
        if not self._pending_edit:
            return
        root, path, started_in_tree = self._pending_edit
        if root != self._current_path or self._search_edit.text():
            self._pending_edit = None
            return
        item = self._find_item_by_path(path)
        if item is None:
            return  # 还没进树（或新建失败）→ 等下一次 populate 或保持不动
        self._pending_edit = None

        session = self._session

        def go():
            if sip.isdeleted(self) or session is not self._session or root != self._current_path or self._search_edit.text():
                return
            if started_in_tree and not self._tree.hasFocus():
                return
            try:
                # 确保祖先都展开，条目才可见、可编辑
                parent = item.parent()
                while parent is not None:
                    self._tree.expandItem(parent)
                    parent = parent.parent()
                self._tree.setCurrentItem(item)
                self._tree.scrollToItem(item)
                self._tree.editItem(item, 0)
            except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
                pass

        QTimer.singleShot(0, go)

    def _new_file_under(self, parent_entry: RemoteEntry, parent_item: QTreeWidgetItem):
        self._new_file_at(parent_entry.path, parent_item)

    def _new_folder_under(self, parent_entry: RemoteEntry, parent_item: QTreeWidgetItem):
        self._new_folder_at(parent_entry.path, parent_item)

    def _rename_entry(self, entry: RemoteEntry, item: Optional[QTreeWidgetItem]):
        """Tree items edit inline; flat search results rename via a name dialog."""
        if item is None:
            session = self._session
            name, accepted = QInputDialog.getText(
                self, t('remote.rename'), t('remote.prompt_rename_to'), text=entry.name)
            if accepted and self._session is session:
                self._do_inline_rename(entry, None, name)
            return
        self._tree.setCurrentItem(item)
        self._tree.scrollToItem(item)
        self._tree.editItem(item, 0)

    def _do_inline_rename(self, entry: RemoteEntry, item: Optional[QTreeWidgetItem], new_name: str):
        """delegate 提交时调用：校验新名字并异步走 SFTP rename。"""
        new_name = (new_name or "").strip()
        if not new_name or new_name == entry.name:
            return
        # 不允许通过重命名跨目录移动
        if "/" in new_name:
            self._error_signal.emit(t("remote.rename"))
            return
        parent_path = posixpath.dirname(entry.path.rstrip("/")) or "/"
        new_path = posixpath.join(parent_path, new_name)
        sess = self._session
        if sess is None:
            return
        parent = item.parent() if item is not None else None

        def retry():
            if item is not None and (sip.isdeleted(item) or item.treeWidget() is not self._tree):
                return
            if item is None and self._search_results.isHidden():
                return
            self._rename_entry(entry, item)

        self._submit_and_refresh(sess, sess.rename, (entry.path, new_path), parent, parent_path,
                                 retry_rename=retry)

    def _selection_entries_including(self, anchor_entry: RemoteEntry,
                                       anchor_item: Optional[QTreeWidgetItem]) -> list[tuple]:
        """右键菜单使用：若 anchor 在当前选中里，返回 [(entry, item), ...] 整批；
        否则只返回 [(anchor_entry, anchor_item)]。"""
        out: list[tuple] = []
        seen = set()
        anchor_in = False
        for e, it in self._selected_file_entries():
            if e.path in seen:
                continue
            seen.add(e.path)
            out.append((e, it))
            if e.path == anchor_entry.path:
                anchor_in = True
        if anchor_in and out:
            return out
        return [(anchor_entry, anchor_item)]

    def _delete_entry(self, entry: RemoteEntry, item: QTreeWidgetItem):
        """单项删除（兼容老调用方），转发到批量删除"""
        self._delete_entries([(entry, item)])

    def _delete_entries(self, entries: list[tuple]):
        """批量删除选中的远端文件/文件夹（一次确认 → 多个 SFTP 操作）。
        entries: [(RemoteEntry, QTreeWidgetItem), ...]
        """
        if not entries:
            return
        sess = self._session
        if sess is None:
            return

        if len(entries) == 1:
            msg = t("remote.confirm_delete_msg", name=entries[0][0].name)
        else:
            msg = t("remote.confirm_delete_many_msg", count=len(entries))

        targets = [(entry, item.parent() if item is not None else None)
                   for entry, item in entries]
        confirm = QMessageBox.question(
            self, t("remote.confirm_delete_title"), f"{sess.host_config.alias}\n{msg}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
            action=t("remote.delete"), danger=True,
            details="\n".join(entry.path for entry, _ in targets),
        )
        if confirm != QMessageBox.StandardButton.Yes or sess is not self._session:
            return

        remaining = len(targets)
        parents = {}
        errors = []

        def finished(entry, parent, _result, error):
            nonlocal remaining
            if error is not None:
                errors.append(f"{entry.path}: {error}")
            # A recursive delete can remove children before failing.
            if error is None or entry.is_dir:
                path = posixpath.dirname(entry.path.rstrip("/")) or "/"
                parents[path] = parent
            remaining -= 1
            if remaining:
                return
            if None in parents.values():
                # A root rebuild or search refresh covers the entire view.
                self._refresh_current_view()
            else:
                for path, item in parents.items():
                    if sip.isdeleted(item):
                        item = self._find_item_by_path(path)
                    if item is not None:
                        self._reload_subtree(item, path)
            if errors:
                self._toast_error("\n".join(errors))

        for entry, parent in targets:
            action = sess.remove_tree if entry.is_dir else sess.remove
            self._submit_file_change(sess, action, (entry.path,),
                                     partial(finished, entry, parent))

    def _on_local_download_finished(self, session, remote_path, open_path, error):
        # A queued result can arrive after disconnect, panel close or host switch.
        if session is not self._session:
            return
        self._on_download_progress(remote_path, -1, -1, session)
        if error:
            self._toast_error(error)
        elif open_path and not QDesktopServices.openUrl(QUrl.fromLocalFile(open_path)):
            self._toast_error(t("explorer.open_default_failed", name=os.path.basename(open_path)))

    def _download_to_local(self, entry: RemoteEntry, *, open_after=False):
        sess = self._session
        if sess is None:
            return
        if not open_after:
            proposed = os.path.join(self._save_directory, os.path.basename(entry.name))
            save_path, _ = QFileDialog.getSaveFileName(self, t("remote.download"), proposed)
            if save_path and self._session is sess:
                self._save_directory = os.path.dirname(save_path)
                self._save_remote_entries(sess, [entry], save_path=save_path)
            return
        # Keep external edits separate from the editor's synchronized cache.
        try:
            directory = tempfile.mkdtemp(prefix="open-", dir=_remote_cache_root())
            save_path = os.path.join(directory, os.path.basename(entry.name))
        except OSError as exc:
            self._toast_error(str(exc))
            return
        # download_with_progress：先写同目录临时文件，大小校验通过后原子替换 ——
        # 中途失败/断线不会留下半成品覆盖用户文件；顺带拿到字节级进度。
        size_hint = entry.size or 0
        self._subtitle_label.setText(
            t("remote.downloading", name=entry.name, done=self._fmt_size(0),
              total=self._fmt_size(size_hint)) if size_hint
            else t("remote.downloading_unknown", name=entry.name)
        )
        self._last_progress_emit_ts = 0.0
        try:
            fut = sess.submit(sess.download_with_progress, entry.path, save_path,
                              self._make_progress_cb(entry.path, sess))
        except RuntimeError as exc:
            self._on_local_download_finished(sess, entry.path, "", str(exc))
            return

        def on_done(f):
            if sip.isdeleted(self):
                return
            try:
                f.result()
            except Exception as exc:
                detail = str(exc) or f"{entry.name}: {type(exc).__name__}"
                self._local_download_finished.emit(sess, entry.path, "", detail)
            else:
                self._local_download_finished.emit(sess, entry.path, save_path, "")
        fut.add_done_callback(on_done)

    def _download_entries_to_local(self, entries: list[tuple]):
        """批量下载到本地：让用户选一个目标文件夹，每个条目保留原名落进去。
        entries: [(RemoteEntry, QTreeWidgetItem), ...]（item 暂未使用，保持签名一致）
        重名时自动 (N) 后缀，避免覆盖用户已有文件。
        """
        if not entries:
            return
        sess = self._session
        if sess is None:
            return
        target_dir = QFileDialog.getExistingDirectory(
            self, t("remote.download_to_folder", count=len(entries)), self._save_directory
        )
        if target_dir and self._session is sess:
            self._save_directory = target_dir
            self._save_remote_entries(sess, [entry for entry, _ in entries], folder=target_dir)

    def _save_remote_entries(self, sess, entries, *, folder=None, save_path=None):
        confirmed_version = None
        if save_path is not None:
            try:
                confirmed_version = explorer_common.download_destination_version(save_path)
            except OSError as exc:
                self._toast_error(str(exc))
                return
        self._enqueue_remote_downloads(sess, [(entry, folder, save_path, confirmed_version)
                                              for entry in entries])

    def _enqueue_remote_downloads(self, sess, requests):
        status = self._download_status
        group = status.enqueue(sess, [request[0] for request in requests])

        def download(entry, folder, save_path, confirmed_version, token):
            task = (group, token)
            if not sip.isdeleted(status):
                status.progress.emit(task, entry.path, -1, -1)
            last_emit = 0.0

            def progress_for(path):
                def progress(done, total):
                    nonlocal last_emit
                    now = time.monotonic()
                    if now - last_emit >= 0.25 or (not entry.is_dir and done == total):
                        last_emit = now
                        if not sip.isdeleted(status):
                            status.progress.emit(task, path, done, total)
                return progress

            if save_path is not None:
                return explorer_common.download_staged_entry(
                    sess, entry, save_path, "save_as", progress_for, confirmed_version=confirmed_version)
            target = explorer_common.local_download_path(folder, entry.name)
            return explorer_common.download_staged_entry(sess, entry, target, "keep", progress_for)

        def finished(path, token, future):
            if sip.isdeleted(status):
                return
            try:
                saved = future.result()
            except (TransferCancelledError, CancelledError):
                status.completed.emit(group, "", "", token, True)
            except Exception as exc:
                status.completed.emit(group, "", f"{path}: {str(exc) or type(exc).__name__}", token, False)
            else:
                status.completed.emit(group, saved, "", token, False)

        for request in requests:
            entry = request[0]
            token = TransferCancellation()
            status.tasks[token] = (request, None)
            try:
                future = sess.submit(token.wrap(download), *request, token)
            except Exception as exc:
                status.completed.emit(group, "", f"{entry.path}: {str(exc) or type(exc).__name__}", token, False)
            else:
                status.tasks[token] = (request, future)
                future.add_done_callback(partial(finished, entry.path, token))

    def _open_terminal_here(self, entry: RemoteEntry):
        self._open_terminal_at_path(entry.path)

    def _open_terminal_at_path(self, path: str):
        if self._session is None:
            return
        self.open_terminal_at.emit(self._session.host_config, path)

    def _on_path_edit_context_menu(self, pos):
        """路径输入框右键：保留默认编辑项，并追加「在此打开终端」。"""
        menu = self._path_edit.createStandardContextMenu()
        path = self._path_edit.text().strip()
        if self._session is not None and path:
            menu.addSeparator()
            act_term = QAction(t("remote.open_terminal_here"), menu)
            act_term.triggered.connect(lambda: self._open_terminal_at_path(path))
            menu.addAction(act_term)
        menu.exec(self._path_edit.mapToGlobal(pos))

    def _upload_at(self, parent_path: str, parent_item: Optional[QTreeWidgetItem]):
        # 多选：一次挑几十个文件是常事，选一个再来一遍太难用；
        # 多个文件走 _upload_paths 的 tar 单流批量路径
        local_paths, _ = QFileDialog.getOpenFileNames(self, t("remote.upload"))
        if not local_paths:
            return
        if self._session is None:
            return
        self._upload_paths(local_paths, parent_path, parent_item)

    def _upload_into(self, dir_entry: RemoteEntry, dir_item: QTreeWidgetItem):
        self._upload_at(dir_entry.path, dir_item)

    # 批量上传的门槛：超过这个条数（或拖进来带目录）就走 tar 单流，
    # 而不是一个文件一条通道。1 个文件按老路走，进度/错误信息更直接。
    _TAR_BATCH_MIN = 2

    def _upload_paths(self, local_paths: list, target_dir: str,
                      target_item: Optional[QTreeWidgetItem]):
        if self._session is None or not local_paths:
            return
        if self._active_transfer_job() is not None:
            self._reopen_transfer_job()
            return
        sess = self._session
        local_paths = list(local_paths)
        label = ProgressText('remote.uploading_to', dst=target_dir)

        def retry_failed(rows):
            if not _same_remote_host(self._session, sess):
                self._toast_error(t('remote.session_lost'))
                return False
            if self._active_transfer_job() is not None:
                self._reopen_transfer_job()
                return False
            self._upload_paths([local_paths[row] for row in rows], target_dir, target_item)
            return True

        job = self._begin_transfer_job([os.path.basename(os.path.normpath(path)) for path in local_paths],
                                       label, retry_failed=retry_failed)
        try:
            multi = len(local_paths) >= self._TAR_BATCH_MIN or any(os.path.isdir(p) for p in local_paths)
            has_tar = multi and self._remote_supports_tar(sess)
            if self._session is not sess or job.was_canceled():
                return
            if has_tar:
                self._upload_batch_tar(sess, local_paths, target_dir, job)
            else:
                self._handle_drop_upload(sess, local_paths, target_dir, job)
        except (TransferCancelledError, CancelledError):
            return
        finally:
            self._end_transfer_job(job)
            if not sip.isdeleted(self) and self._session is sess:
                self._refresh_upload_target(target_item, target_dir)

    def _remote_supports_tar(self, sess) -> bool:
        """远端有没有 tar（按会话缓存，探测本身不阻塞 UI）。"""
        job = self._active_transfer_job()
        scoped = job is not None and job.has_task_actions()
        try:
            fut = sess.submit(sess.remote_has_tar)
            self._wait_future_with_progress(
                [fut], ProgressText('transfer.state_preparing'), tolerate_errors=True,
                abort_sessions=None if scoped else [sess])
            return bool(fut.result())
        except Exception:
            logger.debug("_remote_supports_tar: probe failed", exc_info=True)
            return False

    def _upload_batch_tar(self, sess, local_paths, target_dir, job):
        requests = [job.task_cancellation(index) for index in range(len(local_paths))]

        def prepare_sizes():
            sizes = []
            for path, request in zip(local_paths, requests):
                check_transfer_cancelled()
                if request.cancelled() or os.path.islink(path):
                    size = 0
                elif os.path.isdir(path):
                    size, _ = _scan_upload_tree(path, cancelled=request.cancelled)
                else:
                    size = _upload_size(path)
                sizes.append(size)
            return sizes

        sizes = self._prepare_upload(prepare_sizes)
        label = ProgressText('remote.uploading_many', count=len(local_paths), dst=target_dir)
        self._transfer_archive(sess, local_paths, target_dir, sizes, {'bytes': 0}, label,
                               job=job, rows=list(range(len(local_paths))))

    def _transfer_archive(self, sess, items, target_dir, sizes, live, label,
                          *, job=None, rows=None, on_bytes=None, ready=None):
        rows = rows or []
        attempted = set()
        item_errors = {}
        selection = bool(job and rows and job.has_task_actions()
                         and getattr(type(sess), 'supports_archive_item_selection', False))
        options = {}
        active_item = None

        def should_stop():
            return job is not None and job.was_canceled()

        if selection:
            requests = [job.task_cancellation(row) for row in rows]
            job.allow_cancel_running(False)

            def include(index):
                nonlocal active_item
                if requests[index].cancelled():
                    return False
                attempted.add(index)
                active_item = (index, live['bytes'])
                return True

            def record_error(index, exc):
                item_errors[index] = str(exc) or type(exc).__name__

            shown = None

            def show_active(done):
                nonlocal shown
                if active_item is not None:
                    index, start = active_item
                    if index != shown:
                        shown = index
                        job.set_active_rows([rows[index]])
                    if len(sizes) == len(items) and sizes[index]:
                        job.set_stage_progress((done - start) / sizes[index])

            options.update(should_include=include, on_item_error=record_error)
            on_bytes = show_active

        args = (items, target_dir, sum(sizes), self._make_live_progress_cb(live))
        if selection or on_bytes is not None:
            args += (should_stop,)
        archive_error = None
        skipped = []
        try:
            future = sess.submit(sess.upload_files_tar, *args, **options)
            self._wait_future_with_progress(
                [future], label, tolerate_errors=True, sizes=[sum(sizes)],
                live=live, abort_sessions=None if selection else [sess], on_bytes=on_bytes)
            skipped = future.result() or []
        except CancelledError:
            if job is not None and not sip.isdeleted(job):
                for row in rows:
                    job.finish_cancelled_row(row)
            return []
        except Exception as exc:
            archive_error = str(exc) or type(exc).__name__
        finally:
            if selection and not sip.isdeleted(job):
                job.allow_cancel_running(True)

        if job is not None and sip.isdeleted(job):
            return []
        skipped_paths = dict(skipped)
        for index, item in enumerate(items):
            row = rows[index] if rows else None
            if selection and index not in attempted:
                if archive_error is None or requests[index].cancelled() or should_stop():
                    job.finish_cancelled_row(row)
                    continue
            path = item[0] if isinstance(item, tuple) else item
            error = archive_error or (item_errors.get(index) if selection else skipped_paths.get(path))
            if error is None and ready is not None:
                ready.append(index)
            elif row is not None:
                job.finish_row(row, error, force=bool(error))
        if archive_error:
            return [archive_error]
        return [f'{os.path.basename(path)}: {reason}' for path, reason in skipped]

    def _upload_pairs(self, sess, pairs: list, target_dir: str,
                      rows: Optional[list] = None, *, allow_tar=True, ready=None) -> list:
        """Batch files under their resolved destination names."""
        def prepare_sizes():
            sizes = []
            for src, _dst in pairs:
                check_transfer_cancelled()
                sizes.append(_upload_size(src))
            return sizes

        try:
            sizes = self._prepare_upload(prepare_sizes)
        except (TransferCancelledError, CancelledError):
            return []
        live = {"bytes": 0}
        live_cb = self._make_live_progress_cb(live)
        label = ProgressText("remote.pasting_progress", dst=target_dir)
        job = self._active_transfer_job() if rows else None
        scoped = job is not None and job.has_task_actions()
        rows = rows if job is not None else []

        prefix = []
        total = 0
        for size in sizes:
            prefix.append(total)
            total += size
        cursor = -1

        def on_bytes(done):
            nonlocal cursor
            index, file_bytes = _stream_position(prefix, sizes, done)
            if index != cursor:
                # Pending results are settled by their own future in managed jobs.
                if not scoped:
                    for previous in range(max(0, cursor), index):
                        self._finish_job_row(job, rows[previous])
                cursor = index
                job.set_active_rows([rows[index]])
            size = sizes[index]
            job.set_stage_progress(file_bytes / size if size else 0,
                                   f"{self._fmt_size(file_bytes)} / {self._fmt_size(size)}")

        job_cb = on_bytes if job is not None else None
        if allow_tar and len(pairs) >= self._TAR_BATCH_MIN and self._remote_supports_tar(sess):
            items = [(src, posixpath.basename(dst)) for src, dst in pairs]
            return self._transfer_archive(sess, items, target_dir, sizes, live, label,
                                          job=job, rows=rows, on_bytes=job_cb, ready=ready)

        futures = []
        @wraps(sess.upload_with_progress)
        def upload_if_running(src, dst, callback):
            if job.was_canceled():
                raise TransferCancelledError()
            return sess.upload_with_progress(src, dst, callback)

        for index, (src, dst) in enumerate(pairs):
            operation = sess.upload_with_progress
            if scoped:
                operation = job.task_cancellation(rows[index]).wrap(upload_if_running)
            try:
                future = sess.submit(operation, src, dst, live_cb)
            except RuntimeError as exc:
                future = Future()
                future.set_exception(exc)
            futures.append(future)

        self._wait_future_with_progress(
            futures, label, tolerate_errors=True, sizes=sizes, live=live,
            abort_sessions=None if scoped else [sess], on_bytes=job_cb)
        if job is not None and sip.isdeleted(job):
            return []
        errors = []
        for index, future in enumerate(futures):
            try:
                future.result()
            except (CancelledError, TransferCancelledError):
                if job is not None:
                    job.finish_cancelled_row(rows[index])
            except Exception as exc:
                error = f"{os.path.basename(pairs[index][0])}: {str(exc) or type(exc).__name__}"
                errors.append(error)
                if job is not None:
                    job.finish_row(rows[index], error, force=True)
            else:
                if ready is not None:
                    ready.append(index)
                else:
                    self._finish_job_row(job, rows[index] if job is not None else index)
        return errors

    def _refresh_upload_target(self, target_item: Optional[QTreeWidgetItem],
                               target_dir: str):
        """上传收尾：刷新目标目录（panel/item 已销毁时安全跳过）。"""
        try:
            if not self._search_results.isHidden():
                self._refresh_current_view()
            elif target_item is not None and not sip.isdeleted(target_item):
                entry: RemoteEntry = target_item.data(0, _ROLE_ENTRY)
                if entry and entry.is_dir:
                    self._reload_subtree(target_item, target_dir)
                else:
                    self._populate_tree_root()
            else:
                self._populate_tree_root()
        except RuntimeError:
            logger.debug("_refresh_upload_target: widget gone", exc_info=True)

    def _handle_drop_upload(self, sess, local_paths, target_dir, job):
        pairs = [(path, posixpath.join(target_dir, os.path.basename(os.path.normpath(path))))
                 for path in local_paths]
        def classify():
            directories = []
            for path, _ in pairs:
                check_transfer_cancelled()
                directories.append(not os.path.islink(path) and os.path.isdir(path))
            return directories

        directories = self._prepare_upload(classify)
        if not any(directories):
            self._upload_pairs(sess, pairs, target_dir, rows=list(range(len(pairs))), allow_tar=False)
            return

        for index, (path, remote) in enumerate(pairs):
            if self._session is not sess or job.was_canceled():
                return
            request = job.task_cancellation(index)
            if request.cancelled():
                job.finish_cancelled_row(index)
                continue
            job.set_active_rows([index])
            try:
                if directories[index]:
                    self._upload_local_dir(sess, path, remote, request=request, prefer_tar=False)
                else:
                    self._upload_pairs(sess, [(path, remote)], target_dir, rows=[index], allow_tar=False)
                    continue
            except (TransferCancelledError, CancelledError):
                job.finish_cancelled_row(index)
            except Exception as exc:
                job.finish_row(index, str(exc) or type(exc).__name__)
            else:
                job.finish_row(index)

    # ---------- 内部拖拽：远端 → 远端 移动 ----------

    def _handle_internal_move(self, src_paths: list[str], target_dir: str,
                              target_item: Optional[QTreeWidgetItem]):
        """把源路径(都是同一台主机的远端路径)用 SFTP rename 移到 target_dir。
        sftp.rename 是服务器端原子操作，不需要下载+重传。
        """
        if self._session is None or not src_paths or not target_dir:
            return
        sess = self._session

        # 1) 过滤掉 no-op 和危险情况
        moves: list[tuple[str, str, str]] = []  # (src, dst, name)
        for src in src_paths:
            src = src.rstrip("/") or "/"
            name = posixpath.basename(src) or src
            parent = posixpath.dirname(src) or "/"
            # 已经在目标目录里 → 跳过
            if parent == target_dir.rstrip("/") or parent == target_dir:
                continue
            # 不能移动到自己里/自己子目录里
            target_norm = target_dir.rstrip("/") + "/"
            if target_norm == src + "/" or target_norm.startswith(src + "/"):
                QMessageBox.warning(
                    self, t("remote.op_failed_title"),
                    t("remote.move_into_self", name=name),
                )
                return
            dst = posixpath.join(target_dir, name)
            moves.append((src, dst, name))

        if not moves:
            return  # 全是 no-op

        # 2) 确认
        if len(moves) == 1:
            msg = t("remote.move_confirm_msg_one", name=moves[0][2], target=target_dir)
        else:
            msg = t("remote.move_confirm_msg_many", count=len(moves), target=target_dir)
        reply = QMessageBox.question(
            self, t("remote.move_confirm_title"), msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
            action=t("notice.move"),
            details="\n".join(move[0] for move in moves),
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # 3) 进度对话框 + 后台 rename
        total = len(moves)
        progress = FileProgressDialog(
            ProgressText("remote.move_progress", target=target_dir), total, self)
        progress.setMinimumDuration(300)
        progress.setValue(0)

        done_counter = {"n": 0, "errors": []}
        # 记录受影响的父目录，最后一次性刷新
        affected_parents: set[str] = {target_dir}

        def make_done(src_, name_):
            def cb(f):
                try:
                    f.result()
                except Exception as e:
                    done_counter["errors"].append(f"{name_}: {e}")
                done_counter["n"] += 1
            return cb

        for src, dst, name in moves:
            affected_parents.add(posixpath.dirname(src) or "/")
            fut = sess.submit(sess.rename, src, dst)
            fut.add_done_callback(make_done(src, name))

        # 主线程轮询进度
        from PyQt6.QtCore import QEventLoop
        loop = QEventLoop()
        timer = QTimer()
        timer.setInterval(80)
        def tick():
            try:
                if sip.isdeleted(progress):
                    timer.stop()
                    loop.quit()
                    return
                progress.setValue(done_counter["n"])
                if done_counter["n"] >= total or progress.wasCanceled():
                    timer.stop()
                    loop.quit()
            except RuntimeError:
                # progress 或 panel 在事件循环里被销毁
                timer.stop()
                loop.quit()
        timer.timeout.connect(tick)
        timer.start()
        loop.exec()

        # panel 已销毁就直接收手；移动操作本身在后台线程已完成，
        # 用户已经关掉了 panel/窗口，没必要再做 UI 更新
        if sip.isdeleted(self):
            return
        try:
            if not sip.isdeleted(progress):
                progress.setValue(total)
        except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
            pass

        if done_counter["errors"]:
            try:
                QMessageBox.warning(
                    self, t("remote.op_failed_title"),
                    "\n".join(done_counter["errors"]),
                )
            except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
                pass

        # 4) 刷新受影响的所有父目录（源们 + 目标）
        try:
            for p in affected_parents:
                sess.invalidate_cache(p)
            # 简单粗暴：整树重刷一次，省得逐个找 item
            self._populate_tree_root()
        except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
            pass

    def _sync_download_for_drag(self, entries: list[RemoteEntry]) -> list[str]:
        """同步下载选中文件用于拖出。返回本地临时路径列表。

        拖出操作必须在 startDrag 内完成（QDrag 需要 mime 数据立即就绪），
        所以这里阻塞主线程并跑进度条。文件大小 > 5MB 会提示确认。
        """
        if self._session is None:
            return []
        sess = self._session

        # 体积合理性检查
        big = [e for e in entries if e.size and e.size > 10 * 1024 * 1024]
        if big:
            names = ", ".join(e.name for e in big[:3])
            confirm = QMessageBox.question(
                self, t("remote.title"),
                t("remote.drag_large_confirm", names=names),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
                action=t("remote.download"),
            )
            if confirm != QMessageBox.StandardButton.Yes:
                return []

        local_dir = _remote_cache_dir(sess.host_config.alias, "_drag")

        progress = QProgressDialog(
            t("remote.download"), t("remote.cancel_transfer"), 0, len(entries), self
        )
        progress.setMinimumDuration(300)
        progress.setValue(0)

        done_counter = {"n": 0, "paths": [], "errors": []}

        def make_cb(entry, local_path):
            def cb(f):
                try:
                    f.result()
                    done_counter["paths"].append(local_path)
                except Exception as e:
                    done_counter["errors"].append(f"{entry.name}: {e}")
                done_counter["n"] += 1
            return cb

        for e in entries:
            local_path = os.path.join(local_dir, e.name)
            fut = sess.submit(sess.download, e.path, local_path)
            fut.add_done_callback(make_cb(e, local_path))

        from PyQt6.QtCore import QEventLoop
        loop = QEventLoop()
        timer = QTimer()
        timer.setInterval(80)
        def tick():
            try:
                if sip.isdeleted(progress):
                    timer.stop()
                    loop.quit()
                    return
                progress.setValue(done_counter["n"])
                if done_counter["n"] >= len(entries) or progress.wasCanceled():
                    timer.stop()
                    loop.quit()
            except RuntimeError:
                timer.stop()
                loop.quit()
        timer.timeout.connect(tick)
        timer.start()
        loop.exec()
        try:
            if not sip.isdeleted(progress):
                progress.setValue(len(entries))
        except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
            pass

        if done_counter["errors"]:
            QMessageBox.warning(
                self, t("remote.op_failed_title"),
                "\n".join(done_counter["errors"]),
            )
        return done_counter["paths"]

    def _submit_file_change(self, session, action, args, finished):
        try:
            future = session.submit(action, *args)
        except RuntimeError as exc:
            self._on_file_change_finished(session, finished, None, str(exc))
            return

        def on_done(f):
            result = error = None
            try:
                result = f.result()
            except FileExistsError as exc:
                error = exc
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            if not sip.isdeleted(self):
                self._file_change_finished.emit(session, finished, result, error)

        future.add_done_callback(on_done)

    def _on_file_change_finished(self, session, finished, result, error):
        if session is self._session:
            finished(result, error)

    def _submit_and_refresh(self, session, action, args, parent, path, *, edit_created=False,
                            retry_rename=None):
        root = self._current_path
        query = self._search_edit.text()

        started_in_tree = edit_created and self._tree.hasFocus()

        def same_view():
            return root == self._current_path and query == self._search_edit.text()

        def finished(result, error):
            if retry_rename and isinstance(error, FileExistsError):
                message = t("remote.rename_exists", name=posixpath.basename(args[1]))
                if not same_view():
                    self.error_occurred.emit(message)
                    return
                QMessageBox.warning(self, t("remote.rename"), message)
                if session is self._session and same_view():
                    retry_rename()
                return
            if error is not None:
                self._toast_error(str(error))
                return
            if not same_view():
                return
            live_parent = parent
            if parent is not None and (sip.isdeleted(parent) or parent.treeWidget() is not self._tree):
                live_parent = self._find_item_by_path(path)
                if live_parent is None:
                    return
            if edit_created and (not started_in_tree or self._tree.hasFocus()):
                self._pending_edit = (root, result, started_in_tree)
            if live_parent is None:
                self._refresh_current_view()
            else:
                self._reload_subtree(live_parent, path)

        self._submit_file_change(session, action, args, finished)

    def _reload_subtree(self, item: QTreeWidgetItem, path: str):
        try:
            item.setData(0, _ROLE_LOADED, False)
            item.takeChildren()
        except RuntimeError:
            return
        # 显式刷新 → 绕过缓存
        if self._session is not None:
            self._session.invalidate_cache(path)
        self._on_item_expanded(item)
        # 强制展开
        try:
            self._tree.expandItem(item)
        except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
            pass

    # ---------- utils ----------

    # paramiko / socket 断连时常见的错误片段。命中其中任一 → 提示一键重连
    _DISCONNECT_HINTS = (
        "socket is closed",
        "connection lost",
        "connection reset",
        "connection aborted",
        "connection refused",
        "broken pipe",
        "eof",
        "server connection dropped",
        "transport endpoint is not connected",
        "no existing session",
        "channel closed",
    )

    def _looks_like_disconnect(self, msg: str) -> bool:
        if not msg:
            return False
        low = msg.lower()
        return msg.startswith(t("ssh.reconnect_failed")) or any(h in low for h in self._DISCONNECT_HINTS)

    def _toast_error(self, msg: str):
        self.error_occurred.emit(msg)
        # 断线类错误 → 弹"重连/取消"对话框，而不是冷冰冰的 OK
        if self._looks_like_disconnect(msg) and self._last_connected_host is not None:
            if not self._reconnect_dialog_open and self._recovering_session is None:
                self._prompt_reconnect(msg)
            return
        QMessageBox.warning(self, t("remote.op_failed_title"), msg)

    def _prompt_reconnect(self, msg: str):
        """断线提示 + 一键重连。同一时刻只允许一个对话框存活。"""
        host = self._last_connected_host
        if host is None:
            return
        session = self._session
        generation = self._top_level_gen
        reply = self._connection_prompt(
            host, msg, recovering=msg.startswith(t("ssh.reconnect_failed")), disconnected=True)
        if (reply == QMessageBox.StandardButton.Retry and not sip.isdeleted(self)
                and self._session is session and self._top_level_gen == generation):
            self._reconnect_to(host)

    def _reconnect_to(self, host: HostConfig):
        sess = self._session
        if sess is None or sess.host_config.credential_key != host.credential_key:
            return
        if isinstance(sess, ssh_control.ControlMasterSession):
            self._mfa_login(host)
        else:
            self._connect_to(host)
            if sess.is_alive() and self._recovering_session is None:
                self._populate_tree_root(restoring=True)
