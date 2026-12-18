"""
Git 管理器后端
提供 Git 仓库操作的核心功能
"""
import hashlib
import os
import re
import shutil
import signal
import proxy_settings
import subprocess
import sys
import threading
import time
from enum import Enum
from pathlib import Path
from dataclasses import dataclass
from typing import List, Tuple, Optional
from weakref import WeakValueDictionary
from PyQt6.QtCore import (QObject, pyqtSignal, QFileSystemWatcher, QTimer,
                          QCoreApplication, QThread)

from i18n import t
from app_logging import get_logger

logger = get_logger(__name__)


# 网络类 git 操作（push / pull / fetch 等）的统一超时秒数。
# 本地操作仍用 _run_git 的默认 30s。
GIT_NETWORK_TIMEOUT = 120

# Windows: 窗口化（无控制台）应用 spawn 子进程时若不加 CREATE_NO_WINDOW,
# 每次都会闪出一个 conhost 控制台窗口；状态刷新每 5 秒跑多个 git 命令,
# 不加这个标志在 Windows 上表现为持续闪窗 + 卡顿。
SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

# index.lock 竞争的退避重试间隔：仓库里另有 git 进程（终端里跑的
# `git commit`、AI 助手的 git 操作等）短暂持有锁时，git 自身不等待、
# 直接报 "Unable to create '.../index.lock': File exists"。锁通常在
# 亚秒级释放，重试几次即可消化，避免动辄弹错误框。总计最多等 ~3s：
# stage/unstage 在 GUI 线程执行，预算不能再大。
_LOCK_RETRY_DELAYS = (0.2, 0.4, 0.8, 1.6)

# diff / show 输出交给文本控件前的上限：依赖升级、生成物误提交这类大提交
# `git show --patch` 能吐几十 MB，整段塞进 QTextEdit 会把窗口冻住几十秒。
MAX_DIFF_CHARS = 2_000_000


# Windows and macOS can open the same worktree in more than one Git panel.
_WORKTREE_LOCKS = WeakValueDictionary()
_WORKTREE_LOCKS_GUARD = threading.Lock()


# Git hooks and shell tools can export these for their own repository.
# Authentication, transport settings and author identity still come from the caller.
_REPOSITORY_ENV = frozenset({
    'GIT_DIR', 'GIT_WORK_TREE', 'GIT_IMPLICIT_WORK_TREE', 'GIT_COMMON_DIR',
    'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_QUARANTINE_PATH', 'GIT_SHALLOW_FILE', 'GIT_GRAFT_FILE', 'GIT_NAMESPACE',
    'GIT_PREFIX', 'GIT_REPLACE_REF_BASE',
})


def _git_environment():
    env = os.environ.copy()
    for key in _REPOSITORY_ENV:
        env.pop(key, None)
    return env


def worktree_git_dir(directory: str) -> Optional[str]:
    """Return the metadata directory for this worktree root, including gitfiles."""
    marker = os.path.join(directory, '.git')
    if os.path.isfile(marker):
        try:
            with open(marker, 'rb') as stream:
                prefix, _, target = stream.readline(8192).rstrip(b'\r\n').partition(b': ')
            if prefix != b'gitdir' or not target or b'\0' in target:
                return None
            marker = os.path.normpath(os.path.join(directory, os.fsdecode(target)))
        except OSError:
            return None
    if not os.path.isfile(os.path.join(marker, 'HEAD')):
        return None
    # Linked worktrees keep HEAD locally and share objects and refs via commondir.
    common = marker
    commondir = os.path.join(marker, 'commondir')
    if os.path.isfile(commondir):
        try:
            with open(commondir, 'rb') as stream:
                target = stream.readline(8192).rstrip(b'\r\n')
            if not target or b'\0' in target:
                return None
            common = os.path.join(marker, os.fsdecode(target))
        except OSError:
            return None
    if os.path.isdir(os.path.join(common, 'objects')) and os.path.isdir(os.path.join(common, 'refs')):
        return marker
    return None


def enclosing_worktree(path: str):
    """Return (worktree root, git directory) for the nearest enclosing repository."""
    if not path:
        return None, None
    directory = os.path.realpath(path)
    while True:
        git_dir = worktree_git_dir(directory)
        if git_dir:
            return directory, git_dir
        parent = os.path.dirname(directory)
        if parent == directory:
            return None, None
        directory = parent


def _on_gui_thread() -> bool:
    """当前是否在 Qt GUI 线程（无 QApplication 时按"是"处理，保守不睡）。"""
    app = QCoreApplication.instance()
    if app is None:
        return True
    return QThread.currentThread() == app.thread()


def _lock_retry_delays() -> tuple:
    """退避睡眠只许在工作线程里跑：GUI 线程上返回空梯子（最多立即重试一次）。"""
    return () if _on_gui_thread() else _LOCK_RETRY_DELAYS


def _cap_output(text: str, limit: int = MAX_DIFF_CHARS) -> str:
    """超过上限就截断并加标记；未超过原样返回。"""
    if text is None or len(text) <= limit:
        return text
    return text[:limit] + "\n" + t("git_mgr.output_truncated", limit=limit)


def _is_lock_contention(msg: str) -> bool:
    """判断 git 失败输出是否为锁文件竞争（可安全重试）。

    锁文件路径（index.lock / HEAD.lock / refs 下的 *.lock）在任何
    locale 下都会原样出现在报错里，以此为主要依据；错误描述文案
    （File exists / 无法创建）随系统语言变化，不能依赖。
    """
    if not msg:
        return False
    if 'index.lock' in msg:
        return True
    # 其他锁（如 commit 时的 HEAD.lock、分支 ref 锁）
    low = msg.lower()
    return ('.lock' in msg and ('unable to create' in low
                                or 'file exists' in low
                                or '无法创建' in msg
                                or 'another git process' in low))


def unquote_git_path(path: str) -> str:
    """还原 git C 风格引号路径（如 "docs/\\345\\256\\211.md"）。

    core.quotepath=false 后中文已按 UTF-8 原样输出，但路径含双引号、
    反斜杠或控制字符时 git 仍会加引号转义，这里兜底解码。
    八进制转义是 UTF-8 的单个字节，需先拼成字节串再整体解码。
    非引号包裹的路径原样返回。
    """
    if len(path) < 2 or path[0] != '"' or path[-1] != '"':
        return path
    inner = path[1:-1]
    buf = bytearray()
    i = 0
    simple_escapes = {'n': 0x0A, 't': 0x09, 'r': 0x0D, '\\': 0x5C, '"': 0x22,
                      'a': 0x07, 'b': 0x08, 'f': 0x0C, 'v': 0x0B}
    while i < len(inner):
        ch = inner[i]
        if ch == '\\' and i + 1 < len(inner):
            nxt = inner[i + 1]
            if nxt in '01234567':
                # 最多 3 位八进制 → 一个字节
                val = 0
                j = 0
                while j < 3 and i + 1 + j < len(inner) and inner[i + 1 + j] in '01234567':
                    val = val * 8 + int(inner[i + 1 + j])
                    j += 1
                buf.append(val & 0xFF)
                i += 1 + j
                continue
            if nxt in simple_escapes:
                buf.append(simple_escapes[nxt])
                i += 2
                continue
        buf.extend(ch.encode('utf-8'))
        i += 1
    return buf.decode('utf-8', errors='replace')


class FileStatus(Enum):
    """文件状态枚举"""
    MODIFIED = 'M'      # 已修改
    ADDED = 'A'         # 新增
    DELETED = 'D'       # 已删除
    RENAMED = 'R'       # 重命名
    COPIED = 'C'        # 复制
    UNTRACKED = '?'     # 未跟踪
    IGNORED = '!'       # 忽略
    UNMERGED = 'U'      # 未合并


@dataclass
class GitFile:
    """Git 文件状态数据类"""
    path: str                           # 文件路径（相对于仓库根目录）
    status: FileStatus                  # 文件状态
    old_path: Optional[str] = None      # 重命名时的旧路径
    is_conflict: bool = False           # 是否为未解决的合并冲突（UU/AA/DD 等）


@dataclass
class GitStatus:
    staged: list[GitFile]
    unstaged: list[GitFile]
    branch: str = ""
    oid: str = ""
    upstream: str = ""
    ahead: int = 0
    behind: int = 0
    refs_digest: bytes | None = None
    staged_digest: bytes | None = None

    @property
    def ref_state(self) -> tuple[str, str, str, int, int, bytes | None]:
        return self.branch, self.oid, self.upstream, self.ahead, self.behind, self.refs_digest


@dataclass
class GitStash:
    """Git stash 条目数据类"""
    index: int          # 序号（stash@{N} 中的 N）
    ref: str            # 完整引用，如 'stash@{0}'
    branch: str         # 创建 stash 时所在的分支（解析不出时为空串）
    message: str        # stash 描述
    date: str           # 相对时间，如 '2 hours ago'

    oid: str = ""


@dataclass
class GitCommit:
    """Git 提交记录数据类"""
    hash: str           # 提交哈希
    short_hash: str     # 短哈希
    author: str         # 作者
    date: str           # 日期
    message: str        # 提交信息


@dataclass
class GitBranch:
    """Git 分支数据类"""
    name: str           # 分支名
    is_current: bool    # 是否为当前分支
    is_remote: bool     # 是否为远程分支


class GitManager(QObject):
    """Git 仓库管理器"""

    # 信号
    status_changed = pyqtSignal()       # 状态变更信号
    error_occurred = pyqtSignal(str)    # 错误发生信号
    status_ok = pyqtSignal()            # get_status 真正成功（用于复位错误去重）
    op_output = pyqtSignal(str, str)    # 操作输出信号 (kind, 合并后的 stdout+stderr)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._repo_path: Optional[str] = None
        self._operation = threading.local()
        self._git_dir: Optional[str] = None      # 当前仓库的 .git 目录（同仓短路用）
        self._git_found = False                  # shutil.which('git') 成功过一次就不再查
        self._watcher: Optional[QFileSystemWatcher] = None

        # 备份刷新定时器（5秒间隔）
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(5000)
        self._refresh_timer.timeout.connect(self._on_timer_refresh)

        # 防抖定时器
        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.setInterval(300)
        self._debounce_timer.timeout.connect(self._emit_status_changed)

        # 跟踪在跑的 git 子进程，便于关闭程序或用户取消时一次性 kill
        # （subprocess.run 是阻塞调用，worker 线程在 push/pull hang 住时只能
        # 通过 kill 子进程来让 communicate() 立刻返回。）
        self._active_procs: set = set()
        self._proc_lock = threading.Lock()

        # 应用级 git 代理：通过 HTTPS_PROXY / HTTP_PROXY / ALL_PROXY 注入子进程
        # 环境，覆盖 push/pull/fetch/clone/ls-remote 等所有走 HTTPS 的 git 操作。
        # 注意：对 SSH 协议的远端（git@host:repo.git）不生效；那种需要 ~/.ssh/config 配置。
        self._proxy = None
        self._git_missing_reported = False  # git 缺失只提示一次

    def set_proxy(self, url: str):
        """设置应用内 git 代理（仅影响本程序里的 git 子进程，不改全局 git config）。

        Args:
            url: 形如 'http://127.0.0.1:7897'，传空字符串表示不使用代理。
        """
        self._proxy = url.strip() if url is not None else None

    def get_proxy(self) -> str:
        return self._proxy or ''

    def set_repository(self, path: str, *, exact=False) -> bool:
        """设置仓库路径

        Args:
            path: 目录路径

        Returns:
            是否成功设置（目录是否为 Git 仓库）
        """
        # 检查是否为 Git 仓库
        if exact:
            repo_root = os.path.realpath(path) if path else None
            git_dir = worktree_git_dir(repo_root) if repo_root else None
        else:
            repo_root, git_dir = enclosing_worktree(path)
        if not git_dir:
            self._repo_path = None
            self._git_dir = None
            self._stop_watching()
            return False

        if repo_root == self._repo_path and git_dir == self._git_dir:
            return True

        # git 不在 PATH：以前一路走到 _run_git 才报原始的
        # "[Errno 2] No such file or directory: 'git'"，这里一次性给出明确提示。
        # 找到过一次就缓存住（which 每次都要扫一遍 PATH）。
        if not self._git_found:
            if shutil.which('git') is None:
                self._repo_path = None
                self._git_dir = None
                self._stop_watching()
                if not self._git_missing_reported:
                    self._git_missing_reported = True
                    self.error_occurred.emit(t("git_mgr.git_not_found"))
                return False
            self._git_found = True

        # Respect Git's configured work tree. Never accept a different root
        # when the user explicitly picked one (e.g. if its marker disappeared).
        try:
            result = subprocess.run(
                ['git', 'rev-parse', '--show-toplevel'], cwd=repo_root, env=_git_environment(),
                capture_output=True, text=True, timeout=5, encoding='utf-8',
                errors='replace', creationflags=SUBPROCESS_FLAGS,
            )
            resolved = os.path.realpath(result.stdout.rstrip('\r\n')) if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            resolved = None
        if not resolved or (exact and os.path.normcase(resolved) != os.path.normcase(repo_root)):
            self._repo_path = None
            self._git_dir = None
            self._stop_watching()
            return False
        repo_root = resolved
        self._repo_path = repo_root
        self._git_dir = git_dir
        self._setup_watcher(git_dir)
        self._refresh_timer.start()
        return True

    def _setup_watcher(self, git_dir: str):
        """设置文件监视器

        Args:
            git_dir: .git 目录路径
        """
        self._stop_watching()

        if os.name == 'nt':
            # Qt's Windows directory handles prevent moving an open worktree.
            # Git actions signal changes directly; the timer picks up external edits.
            return
        self._watcher = QFileSystemWatcher(self)
        self._watcher.fileChanged.connect(self._on_file_changed)
        self._watcher.directoryChanged.connect(self._on_dir_changed)

        # 监视关键文件
        index_path = os.path.join(git_dir, 'index')
        head_path = os.path.join(git_dir, 'HEAD')
        refs_path = os.path.join(git_dir, 'refs')

        for path in [index_path, head_path]:
            if os.path.exists(path):
                self._watcher.addPath(path)

        if os.path.isdir(refs_path):
            self._watcher.addPath(refs_path)

    def _stop_watching(self):
        """停止文件监视"""
        if self._watcher:
            self._watcher.deleteLater()
            self._watcher = None
        self._refresh_timer.stop()
        self._debounce_timer.stop()

    def _on_file_changed(self, path: str):
        """文件变更回调"""
        # Re-add path if QFileSystemWatcher dropped it (common when files are
        # replaced atomically, e.g. git's index and HEAD files)
        if self._watcher and os.path.exists(path):
            watched = self._watcher.files()
            if path not in watched:
                self._watcher.addPath(path)
        self._debounce_timer.start()

    def _on_dir_changed(self, path: str):
        """目录变更回调"""
        self._debounce_timer.start()

    def _on_timer_refresh(self):
        """A poll also covers changes queued by the file watcher."""
        self._debounce_timer.stop()
        self._emit_status_changed()

    def pause_polling(self):
        """暂停 5 秒备份轮询定时器（Git 面板不可见时调用，省掉无谓的空转）。

        文件监视器（_watcher）保持启用：隐藏期间 .git 真有变动仍会被记录，
        面板重新可见时由 GitWidget.showEvent 补刷一次，不会丢状态。
        """
        self._refresh_timer.stop()

    def resume_polling(self):
        """恢复 5 秒备份轮询（Git 面板重新可见时调用）。仅在已设置仓库时启动。"""
        if self._repo_path and not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def _emit_status_changed(self):
        """A watcher refresh starts a new backup polling interval."""
        if self._refresh_timer.isActive():
            self._refresh_timer.start()
        self.status_changed.emit()

    def _spawn_git(self, args: list, stdin=None, *, repo_path=None):
        """启动一个 git 子进程并登记到 _active_procs。

        使用 start_new_session=True 让 git 及其子进程（ssh / credential helper）
        进入独立进程组，便于在取消时通过 killpg 一次性结束整棵进程树。

        Args:
            stdin: 传给 Popen 的 stdin（如 subprocess.PIPE，用于喂 patch 等输入）
        """
        env = _git_environment()
        if args[0] in ('status', 'diff', 'diff-files', 'diff-index', 'ls-files'):
            # Background reads can otherwise refresh the on-disk index.
            env['GIT_OPTIONAL_LOCKS'] = '0'
        if args[0] in ('checkout', 'switch', 'stash', 'revert'):
            env['LC_ALL'] = 'C'  # The panel recognizes overwrite, stash and revert diagnostics.
        cwd = repo_path if repo_path is not None else self._repo_path
        # Bind the subprocess to the worktree marker. Git accepts both a .git
        # directory and a gitfile here and cannot walk up into a parent repository.
        command = ['git', '--git-dir=.git', '-c', 'core.quotepath=false']
        if '--' in args:
            # These operands come from selected file rows, including literal glob characters.
            for key in ('GIT_GLOB_PATHSPECS', 'GIT_NOGLOB_PATHSPECS', 'GIT_ICASE_PATHSPECS'):
                env.pop(key, None)
            command.append('--literal-pathspecs')
        env['GIT_TERMINAL_PROMPT'] = '0'
        # GIT_TERMINAL_PROMPT 只管 git 自己的凭据提示，管不到 ssh 的口令 /
        # host-key 确认：从终端启动本程序时子进程继承的 stdin 就是那个 tty，
        # ssh 会挂在上面等输入，直到 GIT_NETWORK_TIMEOUT 才被杀。用户自己设了
        # GIT_SSH_COMMAND / GIT_SSH（自定义 key、plink 等）则尊重用户配置。
        if not env.get('GIT_SSH_COMMAND') and not env.get('GIT_SSH'):
            env['GIT_SSH_COMMAND'] = 'ssh -oBatchMode=yes'
        if stdin is None:
            stdin = subprocess.DEVNULL
        proxy_settings.apply_env(env, self._proxy)
        # Text pipes translate line endings on Windows. Keep patch input and
        # NUL-delimited filenames byte-for-byte intact.
        binary = args[0] == 'apply' or (
            len(args) > 1 and args[0] in ('status', 'diff') and args[1] == '-z')
        proc = subprocess.Popen(
            # core.quotepath=false：默认 true 时非 ASCII 文件名（中文等）在
            # status/diff/log 输出里会变成 "\345\256\211..." 八进制转义，
            # 面板上就显示不出中文名。关掉后按 UTF-8 原样输出。
            command + list(args),
            cwd=cwd,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=not binary,
            # git 的输出（diff 内容、路径等）是 UTF-8；Windows 中文系统的默认
            # locale 编码是 cp936/GBK，不显式指定会在 diff 含中文时抛
            # UnicodeDecodeError（表现为生成提交信息拿不到 diff、查看 diff 报错）
            encoding=None if binary else 'utf-8',
            errors=None if binary else 'replace',
            env=env,
            start_new_session=True,
            creationflags=SUBPROCESS_FLAGS,
        )
        with self._proc_lock:
            self._active_procs.add(proc)
        return proc

    def _kill_proc(self, proc: subprocess.Popen):
        """SIGTERM 整个进程组；失败回落到 proc.terminate()。"""
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                logger.debug("_kill_proc: suppressed exception", exc_info=True)

    def _release_proc(self, proc: subprocess.Popen):
        with self._proc_lock:
            self._active_procs.discard(proc)

    def cancel_running(self, *, deadline=None):
        """终止所有正在运行的 git 子进程（关闭程序或用户取消时调用）。"""
        with self._proc_lock:
            procs = list(self._active_procs)
        for p in procs:
            self._kill_proc(p)
        # Share the grace period across subprocesses and respect the window deadline.
        grace = time.monotonic() + 2
        if deadline is not None:
            grace = min(grace, deadline)
        for p in procs:
            try:
                p.wait(timeout=max(0, grace - time.monotonic()))
            except Exception:
                try:
                    p.kill()
                except Exception:
                    logger.debug("cancel_running: suppressed exception", exc_info=True)

    def run_worktree_operation(self, repository, expected_head, fn):
        """Serialize panel writes to the same worktree and pin subprocess paths."""
        if not repository or self._repo_path != repository:
            return None
        key = os.path.normcase(os.path.realpath(repository))
        with _WORKTREE_LOCKS_GUARD:
            lock = _WORKTREE_LOCKS.get(key)
            if lock is None:
                lock = threading.Lock()
                _WORKTREE_LOCKS[key] = lock

        thread = QThread.currentThread()
        while not thread.isInterruptionRequested():
            if not lock.acquire(timeout=0.05):
                continue
            try:
                if thread.isInterruptionRequested() or self._repo_path != repository:
                    return None
                if expected_head not in (None, ('unknown', '')):
                    if self.get_head_ref(repo_path=repository) != expected_head:
                        self.error_occurred.emit(t("git.operation_head_changed"))
                        return None
                if thread.isInterruptionRequested():
                    return None
                self._operation.repository = repository
                self._operation.expected_head = expected_head
                try:
                    return fn()
                finally:
                    del self._operation.expected_head
                    del self._operation.repository
            finally:
                lock.release()
        return None

    def _operation_head_changed(self, repository) -> bool:
        expected = getattr(self._operation, 'expected_head', None)
        return expected not in (None, ('unknown', '')) and self.get_head_ref(repo_path=repository) != expected

    def _run_git(self, *args, check: bool = True, timeout: int = 30,
                 input_text: str = None, repo_path=None) -> Tuple[bool, str]:
        """执行 git 命令

        Args:
            *args: git 命令参数
            check: 是否检查返回码
            timeout: 超时秒数（push/pull 等网络操作需要更长）
            input_text: 通过 stdin 喂给 git 的文本（如 `git apply -` 的 patch）
            repo_path: 固定本次任务的仓库，防止多条命令之间切换仓库

        Returns:
            (成功与否, 输出内容)

        失败输出显示为锁文件竞争（另一 git 进程正持有 index.lock 等）时
        按 _LOCK_RETRY_DELAYS 退避重试，并在重试前重新核对当前分支。
        """
        repo_path = repo_path or self.repo_path
        if not repo_path:
            return False, t("git_mgr.no_repo_path")

        # GUI 线程上撞锁最多立即重试一次、绝不 sleep（累计 3s 的梯子会把
        # 整个窗口冻住）；工作线程保留完整退避。
        delays = _lock_retry_delays()
        attempts = len(delays) + 1 if delays else 2
        for attempt in range(attempts):
            # The HEAD query itself must not re-enter the guard.
            if (attempt and args[0] not in ('symbolic-ref', 'describe', 'rev-parse')
                    and self._operation_head_changed(repo_path)):
                return False, t("git.operation_head_changed")
            ok, output = self._run_git_once(list(args), check, timeout, input_text,
                                            repo_path=repo_path)
            if ok or not check or not _is_lock_contention(output):
                return ok, output
            if attempt < len(delays):
                logger.info("git %s hit lock contention, retry in %.1fs",
                            args[0] if args else '?', delays[attempt])
                time.sleep(delays[attempt])
        return ok, output

    def _communicate_diff(self, proc, timeout):
        """Drain both pipes while retaining only a bounded prefix of each stream."""
        # A CR immediately before the patch line delimiter can be file content.
        proc.stdout.reconfigure(newline='\n')
        output = [None, None]
        errors = []
        limits = (MAX_DIFF_CHARS + 1, 128 * 1024 + 1)

        def drain(index, stream):
            chunks, kept = [], 0
            try:
                while True:
                    chunk = stream.read(64 * 1024)
                    if not chunk:
                        break
                    remaining = limits[index] - kept
                    if remaining > 0:
                        chunk = chunk[:remaining]
                        chunks.append(chunk)
                        kept += len(chunk)
                output[index] = ''.join(chunks)
            except Exception as exc:
                errors.append(exc)
            finally:
                stream.close()

        readers = [threading.Thread(target=drain, args=(i, stream), daemon=True,
                                    name='git-output-drain')
                   for i, stream in enumerate((proc.stdout, proc.stderr))]
        deadline = time.monotonic() + timeout
        started = []
        try:
            for reader in readers:
                reader.start()
                started.append(reader)
            proc.wait(timeout=max(0, deadline - time.monotonic()))
            for reader in readers:
                reader.join(max(0, deadline - time.monotonic()))
            if any(reader.is_alive() for reader in readers):
                raise subprocess.TimeoutExpired(getattr(proc, 'args', 'git'), timeout)
            if errors:
                raise errors[0]
            return output[0], _cap_output(output[1], 128 * 1024)
        except Exception:
            self._kill_proc(proc)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            for reader in started:
                reader.join(1)
            raise

    def _run_git_once(self, args: list, check: bool, timeout: int,
                      input_text: str, *, repo_path=None) -> Tuple[bool, str]:
        """单次执行 git 命令（无重试），供 _run_git 调用。"""
        proc = None
        try:
            proc = self._spawn_git(
                args,
                stdin=subprocess.PIPE if input_text is not None else None,
                repo_path=repo_path,
            )
            bounded_output = bool(args) and input_text is None and (
                args[0] == 'diff' and '--name-only' not in args
                or args[0] == 'show' and '--patch' in args)
            try:
                if bounded_output:
                    stdout, stderr = self._communicate_diff(proc, timeout)
                else:
                    payload = input_text.encode('utf-8') if args[0] == 'apply' and input_text is not None else input_text
                    stdout, stderr = proc.communicate(input=payload, timeout=timeout)
            except subprocess.TimeoutExpired:
                self._kill_proc(proc)
                try:
                    if bounded_output:
                        proc.wait(timeout=3)
                    else:
                        proc.communicate(timeout=3)
                except Exception:
                    logger.debug("_run_git: suppressed exception", exc_info=True)
                return False, t("git_mgr.timeout")

            if isinstance(stdout, bytes):
                stdout = stdout.decode('utf-8', errors='replace')
                stderr = stderr.decode('utf-8', errors='replace')
            if check and proc.returncode != 0:
                return False, (stderr or '').strip() or (stdout or '').strip()
            return True, stdout
        except (FileNotFoundError, NotADirectoryError) as exc:
            cwd = repo_path if repo_path is not None else self._repo_path
            if cwd and (exc.filename == cwd or not os.path.isdir(cwd)):
                return False, t("git_mgr.repo_path_missing", path=cwd)
            return False, t("git_mgr.git_not_found") if isinstance(exc, FileNotFoundError) else str(exc)
        except Exception as e:
            return False, str(e)
        finally:
            if proc is not None:
                self._release_proc(proc)

    def get_status(self) -> Tuple[List[GitFile], List[GitFile]]:
        """Return staged and unstaged files for callers that only need changes."""
        status = self.get_status_snapshot(with_branch=False)
        return (status.staged, status.unstaged) if status is not None else ([], [])

    def get_status_snapshot(self, *, with_branch=True, repo_path=None) -> GitStatus | None:
        """Read paths, HEAD and upstream from a single machine-readable status."""
        repo_path = repo_path or self.repo_path
        if not repo_path:
            return None
        args = ['status', '-z', '--porcelain=v2', '-uall']
        if with_branch:
            args.extend(('--branch', '--ahead-behind'))
        success, output = self._run_git(*args, repo_path=repo_path)
        if not success:
            self.error_occurred.emit(t("git_mgr.status_failed", error=output))
            return None
        self.status_ok.emit()

        status = GitStatus([], [])
        staged_hash = hashlib.sha256()
        records = iter(output.split('\0'))
        for record in records:
            if record.startswith('# branch.'):
                key, _, value = record[len('# branch.'):].partition(' ')
                if key == 'head':
                    status.branch = value
                elif key == 'oid':
                    status.oid = value
                elif key == 'upstream':
                    status.upstream = value
                elif key == 'ab':
                    ahead, behind = value.split()
                    status.ahead, status.behind = int(ahead), -int(behind)
                continue

            if record.startswith('? '):
                status.unstaged.append(GitFile(path=record[2:], status=FileStatus.UNTRACKED))
                continue
            kind = record[:1]
            field_count = {'1': 8, '2': 9, 'u': 10}.get(kind)
            if field_count is None:
                continue
            fields = record.split(' ', field_count)
            if len(fields) <= field_count:
                continue
            path = fields[field_count]
            old_path = next(records, None) if kind == '2' else None
            # Porcelain v2 includes HEAD/index modes and object IDs. Exclude
            # worktree-only fields so an unstaged edit cannot invalidate a draft.
            if kind == 'u':
                staged_hash.update((record + '\0').encode('utf-8'))
                status.unstaged.append(GitFile(
                    path=path, status=FileStatus.UNMERGED, is_conflict=True))
                continue

            index_status, worktree_status = map(self._parse_status, fields[1])
            if index_status:
                fields_to_hash = (fields[1][0], fields[3], fields[4], fields[6], fields[7], path, old_path or '')
                staged_hash.update(('\0'.join(fields_to_hash) + '\0').encode('utf-8'))
                status.staged.append(GitFile(path=path, status=index_status, old_path=old_path))
            if worktree_status:
                status.unstaged.append(GitFile(path=path, status=worktree_status, old_path=old_path))

        status.staged_digest = staged_hash.digest()
        if with_branch:
            # A graph ref can change without affecting HEAD or ahead/behind counts.
            # Ask Git so packed refs and worktrees use the same refresh logic.
            ok, refs = self._run_git('for-each-ref', '--format=%(refname)%00%(objectname)%00%(symref)',
                                     repo_path=repo_path)
            if ok:
                status.refs_digest = hashlib.sha256(refs.encode('utf-8')).digest()
        return status

    def _parse_status(self, char: str) -> Optional[FileStatus]:
        """解析状态字符

        Args:
            char: 状态字符

        Returns:
            FileStatus 枚举值
        """
        mapping = {
            'M': FileStatus.MODIFIED,
            'A': FileStatus.ADDED,
            'D': FileStatus.DELETED,
            'R': FileStatus.RENAMED,
            'C': FileStatus.COPIED,
            '?': FileStatus.UNTRACKED,
            '!': FileStatus.IGNORED,
            'U': FileStatus.UNMERGED,
        }
        return mapping.get(char)

    def stage_file(self, path: str) -> bool:
        """暂存文件

        Args:
            path: 文件路径

        Returns:
            是否成功
        """
        success, output = self._run_git('add', '--', path)
        if not success:
            self.error_occurred.emit(t("git_mgr.stage_failed", error=output))
            return False
        self.status_changed.emit()
        return True

    def unstage_file(self, path: str) -> bool:
        """取消暂存文件

        Args:
            path: 文件路径

        Returns:
            是否成功
        """
        success, output = self._run_git('reset', 'HEAD', '--', path)
        if not success:
            self.error_occurred.emit(t("git_mgr.unstage_failed", error=output))
            return False
        self.status_changed.emit()
        return True

    def apply_patch(self, patch_text: str, cached: bool = True,
                    reverse: bool = False) -> bool:
        """对暂存区（index）应用一段 patch，用于 hunk 级暂存/取消暂存。

        - 暂存某个 hunk：patch 取自 `git diff`（index→worktree），正向 apply --cached
        - 取消暂存某个 hunk：patch 取自 `git diff --cached`（HEAD→index），
          反向（-R）apply --cached

        Args:
            patch_text: 完整可独立 apply 的 patch 文本（文件头 + 单个 hunk）
            cached: 是否作用于暂存区（--cached）
            reverse: 是否反向应用（-R）

        Returns:
            是否成功
        """
        if not patch_text or not patch_text.strip():
            return False
        args = ['apply']
        if cached:
            args.append('--cached')
        if reverse:
            args.append('-R')
        args += ['--unidiff-zero', '-']
        if not patch_text.endswith('\n'):
            patch_text += '\n'
        success, output = self._run_git(*args, input_text=patch_text)
        if not success:
            self.error_occurred.emit(t("git_mgr.apply_patch_failed", error=output))
            return False
        self.status_changed.emit()
        return True

    def stage_all(self) -> bool:
        """暂存所有文件

        Returns:
            是否成功
        """
        success, output = self._run_git('add', '-A')
        if not success:
            self.error_occurred.emit(t("git_mgr.stage_all_failed", error=output))
            return False
        self.status_changed.emit()
        return True

    def unstage_all(self) -> bool:
        """取消暂存所有文件

        Returns:
            是否成功
        """
        success, output = self._run_git('reset', 'HEAD')
        if not success:
            self.error_occurred.emit(t("git_mgr.unstage_all_failed", error=output))
            return False
        self.status_changed.emit()
        return True

    def discard_changes(self, path: str) -> bool:
        """放弃文件更改

        Args:
            path: 文件路径

        Returns:
            是否成功
        """
        # Only unlink a file when Git positively identifies it as untracked.
        success, status = self._run_git('status', '--porcelain=v1', '-uall', '--', path)
        if not success:
            self.error_occurred.emit(t("git_mgr.discard_failed", error=status))
            return False
        if not status:
            return True
        if self._operation_head_changed(self.repo_path):
            self.error_occurred.emit(t("git_mgr.discard_failed", error=t("git.operation_head_changed")))
            return False
        # A staged deletion and an untracked replacement can share the same name.
        if any(line.startswith('?? ') for line in status.split('\n')):
            try:
                # Remove the directory entry itself, including a dangling symlink.
                # Resolving the final component would delete the link's target.
                root = os.path.realpath(self.repo_path)
                full_path = os.path.join(root, path)
                parent = os.path.realpath(os.path.dirname(full_path))
                if os.path.commonpath((root, parent)) != root:
                    raise ValueError("Path outside repository")
                Path(full_path).unlink(missing_ok=True)
            except (ValueError, OSError) as exc:
                self.error_occurred.emit(t("git_mgr.delete_failed", error=str(exc)))
                return False
        else:
            success, output = self._run_git('checkout', '--', path)
            if not success:
                self.error_occurred.emit(t("git_mgr.discard_failed", error=output))
                return False
        self.status_changed.emit()
        return True

    def commit(self, message: str) -> bool:
        """提交暂存的更改

        Args:
            message: 提交信息

        Returns:
            是否成功
        """
        if not message.strip():
            self.error_occurred.emit(t("git_mgr.commit_empty"))
            return False

        # 存在未解决的合并冲突时拒绝提交，给出明确提示
        # （git 自身也会拒绝，但报错晦涩且夹带英文路径列表）。
        conflicts = self.get_conflict_files()
        if conflicts:
            self.error_occurred.emit(t("git_mgr.commit_conflicts", n=len(conflicts)))
            return False

        success, output = self._run_git('commit', '-m', message)
        if not success:
            if 'nothing to commit' in output or 'nothing added to commit' in output:
                # git 会甩出整段 status 输出（"On branch main / Your branch is
                # up to date…"），对用户只有一句有用：没东西可提交
                self.error_occurred.emit(t("git_mgr.nothing_to_commit"))
            else:
                self.error_occurred.emit(t("git_mgr.commit_failed", error=output))
            return False
        self.status_changed.emit()
        return True

    # ---------- 合并冲突 ----------

    def get_conflict_files(self, *, repo_path=None) -> List[str]:
        """获取当前未解决冲突的文件列表（git diff --diff-filter=U）。"""
        success, output = self._run_git('diff', '-z', '--name-only', '--diff-filter=U', repo_path=repo_path)
        if not success:
            return []
        return [path for path in output.split('\0') if path]

    def is_merging(self, *, repo_path=None) -> bool:
        """仓库是否处于合并中（.git/MERGE_HEAD 存在）。"""
        repo_path = repo_path or self.repo_path
        if not repo_path:
            return False
        git_dir = worktree_git_dir(repo_path)
        if not git_dir:
            return False
        return os.path.exists(os.path.join(git_dir, 'MERGE_HEAD'))

    def merge_abort(self) -> bool:
        """中止合并（git merge --abort），回到合并前状态。

        Returns:
            是否成功
        """
        success, output = self._run_git('merge', '--abort')
        if not success:
            self.error_occurred.emit(t("git_mgr.merge_abort_failed", error=output))
            return False
        self.status_changed.emit()
        return True

    def resolve_conflict_with(self, path: str, side: str) -> bool:
        """对冲突文件整体采用某一方版本并标记为已解决。

        Args:
            path: 文件路径
            side: 'ours'（我方/当前分支） 或 'theirs'（对方/被合并分支）

        Returns:
            是否成功

        注意：一方删除的冲突（DU/UD 等）checkout --ours/--theirs 可能失败，
        此时把 git 的报错原样抛给用户，由其在终端处理。
        """
        if side not in ('ours', 'theirs'):
            return False
        success, output = self._run_git('checkout', f'--{side}', '--', path)
        if not success:
            self.error_occurred.emit(t("git_mgr.resolve_failed", error=output))
            return False
        success, output = self._run_git('add', '--', path)
        if not success:
            self.error_occurred.emit(t("git_mgr.resolve_failed", error=output))
            return False
        self.status_changed.emit()
        return True

    # ---------- Stash ----------

    def stash_save(self, message: str = '', *, repo_path=None) -> Tuple[bool, str]:
        """贮藏当前修改（含未跟踪文件）。

        Args:
            message: stash 说明，可为空

        Returns:
            (是否成功, git 输出)。没有可贮藏的修改时 git 返回成功并输出
            "No local changes to save"，由调用方据此提示用户。
        """
        args = ['stash', 'push', '--include-untracked']
        message = (message or '').strip()
        if message:
            args += ['-m', message]
        success, output = self._run_git(*args, repo_path=repo_path)
        if not success:
            self.error_occurred.emit(t("git_mgr.stash_save_failed", error=output))
            return False, output
        self.status_changed.emit()
        return True, output

    def stash_list(self) -> List[GitStash]:
        """获取 stash 列表（新→旧，index 即 stash@{N} 中的 N）。"""
        if not self._repo_path:
            return []
        sep = '\x1f'
        fmt = sep.join(['%gd', '%cr', '%H', '%gs'])
        success, output = self._run_git('stash', 'list', f'--format={fmt}')
        if not success:
            return []
        stashes: List[GitStash] = []
        for line in output.split('\n'):
            parts = line.split(sep, 3)
            if len(parts) < 4:
                continue
            ref, date, oid, subject = parts
            m = re.match(r'stash@\{(\d+)\}', ref)
            if not m:
                continue
            # subject 形如 "WIP on main: 1234abc msg" 或 "On main: 自定义说明"
            branch, message = '', subject
            m2 = re.match(r'(?:WIP on|On) ([^:]+): (.*)$', subject)
            if m2:
                branch, message = m2.group(1).strip(), m2.group(2).strip()
            stashes.append(GitStash(
                index=int(m.group(1)), ref=ref,
                branch=branch, message=message, date=date, oid=oid,
            ))
        return stashes

    def _stash_op(self, op: str, index: int, error_key: str, expected_oid=None) -> bool:
        """对指定 stash 执行 pop/apply/drop。"""
        ref = f'stash@{{{int(index)}}}'
        if expected_oid is not None:
            ok, actual = self._run_git('rev-parse', '--verify', ref)
            if not ok or actual.strip() != expected_oid:
                self.error_occurred.emit(t("git.operation_stash_changed"))
                return False
        success, output = self._run_git('stash', op, ref)
        if not success:
            self.error_occurred.emit(t(error_key, error=output))
            return False
        self.status_changed.emit()
        return True

    def stash_pop(self, index: int, *, expected_oid=None) -> bool:
        """应用并删除指定 stash（产生冲突时 git 会保留该 stash 并报错）。"""
        return self._stash_op('pop', index, "git_mgr.stash_pop_failed", expected_oid)

    def stash_apply(self, index: int, *, expected_oid=None) -> bool:
        """应用指定 stash（保留该 stash 不删除）。"""
        return self._stash_op('apply', index, "git_mgr.stash_apply_failed", expected_oid)

    def stash_drop(self, index: int, *, expected_oid=None) -> bool:
        """删除指定 stash（不可恢复）。"""
        return self._stash_op('drop', index, "git_mgr.stash_drop_failed", expected_oid)

    def revert_commit(self, commit_hash: str) -> bool:
        """Create an inverse commit and recover from conflicts started by this revert."""
        if not commit_hash:
            return False
        repository = self.repo_path
        git_dir = worktree_git_dir(repository) if repository else None
        if not git_dir:
            error = t("git_mgr.repo_path_missing", path=repository) if repository else t("git_mgr.no_repo_path")
            self.error_occurred.emit(t("git_mgr.revert_failed", error=error))
            return False

        metadata = Path(git_dir)
        operation_markers = ('REVERT_HEAD', 'CHERRY_PICK_HEAD', 'MERGE_HEAD',
                             'sequencer', 'rebase-merge', 'rebase-apply')
        # Root refs can live in reftable instead of individual files.
        if (any(os.path.lexists(metadata / marker) for marker in operation_markers)
                or any(self._run_git('show-ref', '--verify', '--hash', root_ref, repo_path=repository)[0]
                       for root_ref in ('REVERT_HEAD', 'CHERRY_PICK_HEAD'))):
            self.error_occurred.emit(t("git_mgr.revert_failed", error=t("git_mgr.revert_in_progress")))
            return False

        ok, target = self._run_git(
            'rev-parse', '--verify', '--end-of-options', f'{commit_hash}^{{commit}}',
            repo_path=repository)
        if not ok:
            self.error_occurred.emit(t("git_mgr.revert_failed", error=target))
            return False
        target = target.strip()
        success, output = self._run_git('revert', '--no-edit', target, repo_path=repository)
        if not success:
            active, current_target = self._run_git(
                'show-ref', '--verify', '--hash', 'REVERT_HEAD', repo_path=repository)
            if not active:
                # Older Git cannot verify root refs with show-ref. Read the exact
                # marker so a tag named REVERT_HEAD can never stand in for it.
                try:
                    current_target = (metadata / 'REVERT_HEAD').read_text(encoding='ascii')
                except (OSError, UnicodeError):
                    current_target = ''
            if current_target.strip() == target and self.get_conflict_files(repo_path=repository):
                aborted, abort_output = self._run_git('revert', '--abort', repo_path=repository)
                if aborted:
                    # Git's conflict advice applies only while the revert is in progress.
                    diagnostic = '\n'.join(line for line in output.splitlines() if not line.startswith('hint:'))
                    output = t("git_mgr.revert_rolled_back", error=diagnostic)
                else:
                    output = t("git_mgr.revert_abort_failed", error=output, abort_error=abort_output)
            self.error_occurred.emit(t("git_mgr.revert_failed", error=output))
        self.status_changed.emit()
        return success

    def reset_to_commit(self, commit_hash: str, mode: str = 'mixed') -> bool:
        """重置当前分支到某次提交（git reset --<mode>）。

        会改写本地历史，仅适合未 push 的提交。
        - soft：保留工作区与暂存区（撤销提交但保留改动为已暂存）
        - mixed：保留工作区，清空暂存区（默认）
        - hard：丢弃工作区改动（危险，不可恢复）

        Args:
            commit_hash: 目标提交 hash
            mode: 'soft' | 'mixed' | 'hard'

        Returns:
            是否成功
        """
        if not commit_hash:
            return False
        if mode not in ('soft', 'mixed', 'hard'):
            mode = 'mixed'
        success, output = self._run_git('reset', f'--{mode}', commit_hash)
        if not success:
            self.error_occurred.emit(t("git_mgr.reset_failed", error=output))
        self.status_changed.emit()
        return success

    def get_diff(self, path: str, staged: bool = False) -> str:
        """获取文件 diff

        Args:
            path: 文件路径
            staged: 是否获取暂存区的 diff

        Returns:
            diff 内容
        """
        if staged:
            success, output = self._run_git('diff', '--cached', '--', path)
        else:
            success, output = self._run_git('diff', '--', path)

        if not success:
            return t("git_mgr.diff_failed", error=output)

        return _cap_output(output)

    def get_current_branch(self) -> str:
        """获取当前分支名

        Returns:
            分支名（detached HEAD 时返回短 hash）
        """
        success, output = self._run_git('rev-parse', '--abbrev-ref', 'HEAD')
        if success:
            branch = output.strip()
            if branch == "HEAD":
                # Detached HEAD — return short commit hash instead
                ok, short = self._run_git('rev-parse', '--short', 'HEAD')
                if ok:
                    return f"(detached {short.strip()})"
            return branch
        return "unknown"

    def is_detached_head(self) -> bool:
        """Check if HEAD is detached."""
        success, output = self._run_git('rev-parse', '--abbrev-ref', 'HEAD')
        return success and output.strip() == "HEAD"

    def get_head_ref(self, *, repo_path=None) -> Tuple[str, str]:
        """获取 HEAD 当前指向的引用

        Returns:
            (kind, name)
            - ('local',    branch_name)  HEAD 指向本地分支
            - ('tag',      tag_name)     detached 且 HEAD 正好等于某个 tag
            - ('detached', short_hash)   detached 且不匹配任何 tag
            - ('unknown',  '')           查询失败
        """
        success, output = self._run_git('symbolic-ref', '--quiet', 'HEAD', repo_path=repo_path)
        if success and output.startswith('refs/heads/'):
            return ('local', output.rstrip('\n').removeprefix('refs/heads/'))
        # detached：先看是否正好落在某个 tag 上
        ok, tag = self._run_git('describe', '--tags', '--exact-match', 'HEAD', repo_path=repo_path)
        if ok and tag.strip():
            return ('tag', tag.strip())
        ok, short = self._run_git('rev-parse', '--short', 'HEAD', repo_path=repo_path)
        if ok:
            return ('detached', short.strip())
        return ('unknown', '')

    def get_branches(self, *, repo_path=None) -> List[GitBranch]:
        """List local and remote branches, excluding symbolic remote HEADs."""
        success, output = self._run_git(
            'for-each-ref', '--format=%(refname)%00%(HEAD)%00%(symref)',
            'refs/heads', 'refs/remotes', repo_path=repo_path)
        branches = []
        if success:
            for line in output.rstrip('\n').split('\n'):
                if not line:
                    continue
                ref, current, symbolic_target = line.split('\0')
                if ref.startswith('refs/heads/'):
                    branches.append(GitBranch(
                        ref.removeprefix('refs/heads/'), current == '*', False))
                elif ref.startswith('refs/remotes/') and not symbolic_target:
                    branches.append(GitBranch(ref.removeprefix('refs/remotes/'), False, True))
        return branches

    def get_tags(self, *, repo_path=None) -> List[str]:
        """获取所有 tag 名

        Returns:
            tag 名列表（按 creatordate 倒序）
        """
        success, output = self._run_git('tag', '--list', '--sort=-creatordate', repo_path=repo_path)
        if not success:
            return []
        return [line.strip() for line in output.splitlines() if line.strip()]

    def checkout_branch(self, name: str) -> bool:
        """切换分支

        Args:
            name: 分支名

        Returns:
            是否成功
        """
        success, output = self._run_git('checkout', name)
        if not success:
            self.error_occurred.emit(t("git_mgr.checkout_failed", error=output))
            return False
        self.status_changed.emit()
        return True

    def create_branch(self, name: str, start_point: Optional[str] = None, checkout: bool = True) -> bool:
        """Create a branch, switching to it unless checkout is disabled."""
        success, output = self.try_create_branch(name, start_point, checkout=checkout)
        if not success:
            self.error_occurred.emit(t("git_mgr.create_branch_failed", error=output))
        return success

    def try_create_branch(self, name: str, start_point: Optional[str] = None, *,
                          checkout: bool = True, repo_path=None) -> Tuple[bool, str]:
        name = (name or '').strip()
        if not name:
            return False, t("git_mgr.branch_name_empty")
        args = ['checkout', '-b', name] if checkout else ['branch', '--', name]
        if start_point:
            args.append(start_point)
        if checkout:
            args.append('--')
        success, output = self._run_git(*args, repo_path=repo_path)
        if success:
            self.status_changed.emit()
        return success, output

    def delete_branch(self, name: str, force: bool = False) -> Tuple[bool, str]:
        """删除本地分支。

        Args:
            name: 分支名
            force: True 时使用 -D 强制删除（即使未合并）

        Returns:
            (是否成功, 错误/输出文本)。失败时调用方可据此判断是否
            需要给用户提供"force 删除"的二次确认（git 在未合并分支上
            的报错包含 'not fully merged'）。
        """
        name = (name or '').strip()
        if not name:
            return False, t("git_mgr.branch_name_empty")
        flag = '-D' if force else '-d'
        success, output = self._run_git('branch', flag, name)
        if not success:
            return False, output
        self.status_changed.emit()
        return True, output

    def checkout_ref(self, kind: str, name: str) -> bool:
        success, output = self.try_checkout_ref(kind, name)
        if not success:
            self.error_occurred.emit(t("git_mgr.checkout_failed", error=output))
        return success

    def try_checkout_ref(self, kind: str, name: str, *, repo_path=None) -> Tuple[bool, str]:
        """Switch refs and return Git's diagnostic to the caller."""
        repo_path = repo_path or self.repo_path
        if kind == 'local':
            args = ('switch', '--no-guess', '--', name)
        elif kind == 'remote':
            return self._checkout_tracking_branch(name, repo_path)
        elif kind == 'tag':
            args = ('checkout', '--detach', f'refs/tags/{name}', '--')
        elif kind == 'commit' and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', name):
            args = ('checkout', '--detach', name, '--')
        else:
            return False, f"unknown ref kind: {kind}"

        success, output = self._run_git(*args, repo_path=repo_path)
        if success:
            self.status_changed.emit()
        return success, output

    def _checkout_tracking_branch(self, name: str, repo_path) -> Tuple[bool, str]:
        upstream = f'refs/remotes/{name}'
        success, output = self._run_git(
            'for-each-ref', '--format=%(refname:lstrip=2)%00%(upstream)',
            'refs/heads', repo_path=repo_path)
        if not success:
            return success, output

        local_branches = dict(line.split('\0', 1) for line in output.split('\n') if line)
        _, _, short_name = name.partition('/')
        matching = [branch for branch, ref in local_branches.items() if ref == upstream]
        if matching:
            branch = short_name if short_name in matching else matching[0]
            return self.try_checkout_ref('local', branch, repo_path=repo_path)

        # Preserve any existing branch with a different upstream. When the short
        # name is taken, use a local name that identifies the selected remote.
        branch = short_name
        if self._branch_name_taken(branch, local_branches):
            base = name.replace('/', '-')
            branch = base
            suffix = 2
            while self._branch_name_taken(branch, local_branches):
                branch = f'{base}-{suffix}'
                suffix += 1

        success, output = self._run_git(
            'checkout', '--track', '-b', branch, upstream, '--', repo_path=repo_path)
        if success:
            self.status_changed.emit()
        return success, output

    @staticmethod
    def _branch_name_taken(name: str, branches) -> bool:
        return any(existing == name or existing.startswith(name + '/')
                   or name.startswith(existing + '/') for existing in branches)

    def get_recent_commits(self, count: int = 10) -> List[GitCommit]:
        """获取最近的提交记录

        Args:
            count: 获取数量

        Returns:
            提交记录列表
        """
        commits: List[GitCommit] = []

        # 使用 %x00 作为分隔符
        format_str = '%H%x00%h%x00%an%x00%ad%x00%s'
        success, output = self._run_git('log', f'-{count}', f'--format={format_str}', '--date=short')

        if not success:
            return commits

        for line in output.strip().splitlines():
            parts = line.split('\x00')
            if len(parts) >= 5:
                commits.append(GitCommit(
                    hash=parts[0],
                    short_hash=parts[1],
                    author=parts[2],
                    date=parts[3],
                    message=parts[4]
                ))

        return commits

    @property
    def repo_path(self) -> Optional[str]:
        """获取仓库路径"""
        return getattr(self._operation, 'repository', self._repo_path)

    def is_valid_repo(self) -> bool:
        """检查是否为有效的 Git 仓库"""
        return self._repo_path is not None

    _GIT_HOST_RE = re.compile(r"https?://([^/'\s]+)")

    def _humanize_git_error(self, output: str) -> str:
        """把常见的原始 git 网络/认证报错翻译成用户能看懂、可操作的提示。

        识别不了的报错原样返回，避免把真实信息吞掉。
        """
        low = output.lower()
        m = self._GIT_HOST_RE.search(output)
        host = m.group(1) if m else t("git_mgr.err_remote_host")
        if ('could not read username' in low
                or 'could not read password' in low
                or 'terminal prompts disabled' in low):
            return t("git_mgr.err_no_credentials", host=host)
        if 'authentication failed' in low or 'invalid username or password' in low:
            return t("git_mgr.err_auth_failed", host=host)
        m = re.search(r"could not resolve host:?\s*(\S+)", low)
        if m:
            return t("git_mgr.err_host_unreachable", host=m.group(1).strip("'\""))
        return output

    def _branch_for_sync(self, repo_path, expected_branch=None):
        ok, output = self._run_git('symbolic-ref', '--quiet', 'HEAD', repo_path=repo_path)
        if not ok:
            return None, output
        local_ref = output.rstrip('\n')
        if expected_branch is not None and local_ref != f'refs/heads/{expected_branch}':
            return None, t("git.push_branch_changed")
        return local_ref, ''

    def _upstream_for_ref(self, local_ref, repo_path):
        ok, output = self._run_git(
            'for-each-ref', '--format=%(upstream:remotename)%00%(upstream:remoteref)',
            local_ref, repo_path=repo_path)
        if not ok:
            return None, output
        remote, _, ref = output.partition('\n')[0].partition('\0')
        return ((remote, ref) if remote and ref else None), ''

    def _sync_target(self, repo_path, remote, branch, *, expected_branch=None):
        """Resolve the local ref and its upstream unless a target was supplied."""
        local_ref, error = self._branch_for_sync(repo_path, expected_branch)
        if not local_ref:
            return None, error
        if remote is None and branch is None:
            upstream, error = self._upstream_for_ref(local_ref, repo_path)
            if error:
                return None, error
            if upstream:
                upstream_remote, upstream_ref = upstream
                return (upstream_remote, local_ref, upstream_ref), ''
            if expected_branch is not None:
                return None, t("git.push_upstream_changed")
        if branch:
            local_ref = f'refs/heads/{branch}'
        return (remote or 'origin', local_ref, local_ref), ''

    def prepare_push(self, expected_branch=None, *, repo_path=None):
        """Return the current branch and remotes to offer, or None for an upstream."""
        local_ref, error = self._branch_for_sync(repo_path, expected_branch)
        if not local_ref:
            self._push_error(error or "Cannot push in detached HEAD state")
            return None
        upstream, error = self._upstream_for_ref(local_ref, repo_path)
        if error:
            self._push_error(error)
            return None
        branch = local_ref.removeprefix('refs/heads/')
        if upstream:
            return branch, None

        ok, output = self._run_git('remote', repo_path=repo_path)
        remotes = output.rstrip('\n').split('\n') if ok and output else []
        if not remotes:
            self._push_error(t("git.publish_no_remote") if ok else output)
            return None
        return branch, remotes

    def publish_branch(self, branch: str, remote: str, *, repo_path=None) -> bool:
        """Publish the branch named in the confirmation and set its upstream."""
        local_ref, error = self._branch_for_sync(repo_path, branch)
        if not local_ref:
            return self._push_error(error or t("git.push_branch_changed"))
        upstream, error = self._upstream_for_ref(local_ref, repo_path)
        if error or upstream:
            return self._push_error(error or t("git.push_upstream_changed"))
        ok, output = self._run_git('remote', repo_path=repo_path)
        if not ok or remote not in output.split('\n'):
            return self._push_error(t("git.publish_remote_changed") if ok else output)
        return self._push_ref(remote, local_ref, local_ref, repo_path, set_upstream=True)

    def push(self, remote: str = None, branch: str = None, *,
             repo_path=None, expected_branch=None) -> bool:
        """Push the current branch to its upstream, or use an explicit target."""
        repo_path = repo_path or self.repo_path
        target, error = self._sync_target(repo_path, remote, branch, expected_branch=expected_branch)
        if target is None:
            return self._push_error(error or "Cannot push in detached HEAD state")
        remote, local_ref, upstream_ref = target
        return self._push_ref(remote, local_ref, upstream_ref, repo_path)

    def _push_ref(self, remote, local_ref, upstream_ref, repo_path, *, set_upstream=False) -> bool:
        options = ('--set-upstream',) if set_upstream else ()
        success, output = self._run_git(
            'push', *options, '--', remote, f'{local_ref}:{upstream_ref}',
            timeout=GIT_NETWORK_TIMEOUT, repo_path=repo_path)
        if not success:
            return self._push_error(self._humanize_git_error(output))
        return True

    def _push_error(self, message: str) -> bool:
        self.error_occurred.emit(t("git_mgr.push_failed", error=message))
        return False

    def _run_git_verbose(self, *args, timeout: int = GIT_NETWORK_TIMEOUT, repo_path=None) -> Tuple[bool, str]:
        """跑 git 命令并返回 (成功, 合并输出)。

        push/pull 的有用信息分散在 stdout（合并摘要/diffstat）和 stderr
        （远程进度、来自 URL、ref 更新），这里把两者合起来按自然顺序返回，
        便于直接展示给用户。

        与 _run_git 同样处理锁竞争重试（pull 的 merge 阶段也要拿
        index.lock）；本函数只在后台线程调用，重试等待不冻结 UI。
        """
        repo_path = repo_path or self.repo_path
        if not repo_path:
            return False, t("git_mgr.no_repo_path")
        delays = _lock_retry_delays()
        attempts = len(delays) + 1 if delays else 2
        for attempt in range(attempts):
            if attempt and self._operation_head_changed(repo_path):
                return False, t("git.operation_head_changed")
            ok, output = self._run_git_verbose_once(list(args), timeout, repo_path=repo_path)
            if ok or not _is_lock_contention(output):
                return ok, output
            if attempt < len(delays):
                logger.info("git %s hit lock contention, retry in %.1fs",
                            args[0] if args else '?', delays[attempt])
                time.sleep(delays[attempt])
        return ok, output

    def _run_git_verbose_once(self, args: list, timeout: int, *, repo_path=None) -> Tuple[bool, str]:
        proc = None
        try:
            proc = self._spawn_git(args, repo_path=repo_path)
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                self._kill_proc(proc)
                try:
                    proc.communicate(timeout=3)
                except Exception:
                    logger.debug("_run_git_verbose: suppressed exception", exc_info=True)
                return False, t("git_mgr.timeout")
            err = (stderr or '').strip()
            out = (stdout or '').strip()
            combined = "\n".join(p for p in (err, out) if p)
            return proc.returncode == 0, combined
        except FileNotFoundError:
            return False, t("git_mgr.git_not_found")
        except Exception as e:
            return False, str(e)
        finally:
            if proc is not None:
                self._release_proc(proc)

    def fetch(self, remote: str = None) -> bool:
        """Refresh all remote-tracking refs, or fetch just the specified remote."""
        target = ('--', remote) if remote else ('--all',)
        success, _ = self._run_git(
            'fetch', '--quiet', *target, timeout=GIT_NETWORK_TIMEOUT)
        return success

    def pull(self, remote: str = None, branch: str = None, *, repo_path=None) -> bool:
        """Pull from the current branch's upstream, or use an explicit target."""
        repo_path = repo_path or self.repo_path
        target, error = self._sync_target(repo_path, remote, branch)
        if target is None:
            self.error_occurred.emit(t("git_mgr.pull_failed", error=error or "Cannot pull in detached HEAD state"))
            return False
        remote, _, upstream_ref = target
        success, output = self._run_git_verbose(
            'pull', '--', remote, upstream_ref, timeout=GIT_NETWORK_TIMEOUT, repo_path=repo_path)
        if not success:
            self.error_occurred.emit(t("git_mgr.pull_failed", error=self._humanize_git_error(output)))
            return False
        self.op_output.emit('pull', output)
        self.status_changed.emit()
        return True

    def get_ahead_behind(self) -> tuple:
        """获取本地与远程的提交差异数

        Returns:
            (ahead_count, behind_count) 领先和落后的提交数
        """
        success, output = self._run_git('rev-list', '--left-right', '--count', '@{upstream}...HEAD', check=False)
        if not success:
            return (0, 0)

        parts = output.strip().split()
        if len(parts) == 2:
            try:
                return (int(parts[1]), int(parts[0]))  # ahead, behind
            except ValueError:  # 非法值按未提供处理
                pass
        return (0, 0)

    def get_log(self, limit: int = 150, all_branches: bool = True,
                skip: int = 0, *, repo_path=None) -> List[dict]:
        """获取提交历史（含父提交，用于画 graph）。

        返回 [{hash, short, parents:[...], author, subject, refs:[...]}, ...]，
        按 --date-order 排列（新→旧）。skip>0 时跳过前 N 条（graph 增量翻页用）。
        """
        repo_path = repo_path or self.repo_path
        if not repo_path:
            return []
        sep = '\x1f'
        fmt = sep.join(['%H', '%P', '%an', '%s', '%D'])
        args = ['log', '--date-order', f'--pretty=format:{fmt}', f'-n{limit}']
        if skip > 0:
            args.append(f'--skip={skip}')
        if all_branches:
            args.insert(1, '--all')
        ok, out = self._run_git(*args, check=False, repo_path=repo_path)
        if not ok:
            return []
        commits: List[dict] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split(sep)
            if len(parts) < 5 or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', parts[0]):
                continue
            h, parents, author, subject, refs = parts[:5]
            commits.append({
                'hash': h,
                'short': h[:7],
                'parents': parents.split() if parents.strip() else [],
                'author': author,
                'subject': subject,
                'refs': [r.strip() for r in refs.split(',') if r.strip()],
            })
        return commits

    def get_commit_show(self, commit_hash: str) -> str:
        """获取某次提交的详情（摘要 + 改动），用于点击 graph 时展示。"""
        ok, out = self._run_git(
            'show', commit_hash, '--stat', '--patch',
            '--format=commit %H%nAuthor: %an <%ae>%nDate:   %ad%n%n    %s%n%n%b',
            check=False,
        )
        # check=False 时 _run_git 失败会把错误信息放进 out，直接回传即可
        return _cap_output(out)

    def refresh(self):
        """手动刷新状态"""
        self.status_changed.emit()
