"""MainWindow 的远程（SSH/SFTP）侧面板混入（从 main_window.py 拆出）。

面板搭建、显示/隐藏、主机连接、SSH 终端标签/新窗口、远程文件编辑。
纯方法搬迁，行为不变；_open_ssh_in_new_window 构造新窗口/进程级窗口
计数经 host_class(self) 落到 MainWindow。分屏布局管道方法留在主类。
"""
import getopt
import os
import shlex
import sys
import posixpath
import re
from concurrent.futures import ThreadPoolExecutor
from PyQt6 import sip
from PyQt6.QtCore import QTimer, Qt, QObject, pyqtSignal
from PyQt6.QtGui import QKeySequence
from i18n import t
from app_logging import get_logger
# RemoteExplorerPanel 在 _ensure_remote_panel 里按需 import：它的 import 链
# 拉进 ssh_control → ssh_session → paramiko/cryptography，占启动 import 时间
# 近三成，而远程面板默认隐藏、多数会话根本不打开。
# 进程级共享类属性 / 构造新窗口经 window_host.host_class(self) 落到真 MainWindow
from window_host import host_class

logger = get_logger(__name__)


def _linux_processes():
    """Read PID, parent PID and executable name directly from Linux procfs."""
    rows = []
    try:
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdecimal():
                    continue
                try:
                    with open(os.path.join(entry.path, "stat"), "rb") as stream:
                        header, separator, fields = stream.read().rpartition(b") ")
                    # The comm field can contain spaces and closing parentheses.
                    _, opening, name = header.partition(b" (")
                    if not separator or not opening:
                        continue
                    parent = int(fields.split(None, 2)[1])
                    rows.append((int(entry.name), parent, os.fsdecode(name)))
                except (OSError, ValueError, IndexError):
                    continue  # A process may exit or be inaccessible during the scan.
    except OSError:
        pass
    return rows


def _ssh_process_args(pid):
    """Recover argument boundaries that ps removes from options like ProxyCommand."""
    try:
        if sys.platform.startswith("linux"):
            with open(f"/proc/{pid}/cmdline", "rb") as stream:
                argv = stream.read().rstrip(b"\0").split(b"\0")
        elif sys.platform == "darwin":
            import ctypes
            # Darwin KERN_PROCARGS2 returns argc, the executable path, padding,
            # argv and the environment. Only decode the counted arguments.
            size = ctypes.c_size_t(os.sysconf("SC_ARG_MAX"))
            buffer = ctypes.create_string_buffer(size.value)
            mib = (ctypes.c_int * 3)(1, 49, pid)
            if ctypes.CDLL(None).sysctl(mib, 3, buffer, ctypes.byref(size), None, 0):
                return None
            raw = buffer.raw[:size.value]
            count = int.from_bytes(raw[:4], sys.byteorder, signed=True)
            if count <= 0:
                return None
            start = raw.index(b"\0", 4)
            argv = raw[start:].lstrip(b"\0").split(b"\0", count)[:count]
        else:
            return None
        if not argv or os.path.basename(argv[0]) != b"ssh":
            return None
        return shlex.join(os.fsdecode(arg) for arg in argv)
    except (OSError, ValueError):
        return None


class _PasteProbeRelay(QObject):
    """粘图前的 ssh 进程探测在工作线程跑，结果经它回 GUI 线程。

    它归 GUI 线程所有，工作线程 emit 就是队列投递；比 QTimer.singleShot
    （在没有事件循环的线程里永远不触发）和 invokeMethod（混入类里的槽注册
    不可靠）都稳。
    """
    done = pyqtSignal(object, object, str, object)  # term, ssh 命令行, local_path, request


class RemotePanelMixin:

    def _init_remote_state(self):
        """RemotePanelMixin 的实例状态（唯一默认值）"""
        self._remote_split_horizontal = True    # 与本地 Explorer 一样默认左右并排
        self._skip_auto_ssh_tab_once = False    # 连上后跳过一次"自动开 SSH tab"

    def _setup_remote_panel(self):
        """设置 Remote Explorer 面板（SSH/SFTP）"""
        from PyQt6.QtWidgets import (
            QVBoxLayout, QHBoxLayout, QFrame, QLabel, QPushButton, QCheckBox, QSplitter
        )

        layout = QVBoxLayout(self.remote_panel_container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 标题栏
        self._remote_header = QFrame()
        self._remote_header.setStyleSheet("""
            QFrame { background-color: #16213e; border-bottom: 1px solid #3d3d5c; }
        """)
        rh_layout = QHBoxLayout(self._remote_header)
        rh_layout.setContentsMargins(10, 5, 10, 5)

        self._remote_title = QLabel(t("remote.title"))
        self._remote_title.setStyleSheet("color: #38bdf8; font-weight: bold;")
        rh_layout.addWidget(self._remote_title)
        rh_layout.addStretch()

        # 分屏方向切换 checkbox（与 Explorer 行为一致：勾选=左右分屏，不勾=上下分屏）
        self._remote_split_checkbox = QCheckBox(t("explorer.left_right_split"))
        self._remote_split_checkbox.setToolTip(t("explorer.split_tooltip"))
        self._remote_split_checkbox.setStyleSheet("""
            QCheckBox { color: #888; font-size: 11px; spacing: 4px; }
            QCheckBox:hover { color: #eaeaea; }
            QCheckBox::indicator { width: 14px; height: 14px; }
            QCheckBox::indicator:unchecked {
                border: 1px solid #3d3d5c; border-radius: 2px; background-color: #16213e;
            }
            QCheckBox::indicator:checked {
                border: 1px solid #667eea; border-radius: 2px; background-color: #667eea;
            }
        """)
        self._remote_split_checkbox.setChecked(self._remote_split_horizontal)
        self._remote_split_checkbox.stateChanged.connect(self._on_remote_split_orientation_changed)
        rh_layout.addWidget(self._remote_split_checkbox)

        # 弹簧模式 checkbox（与 Explorer 共用同一个全局开关，两处自动同步）
        self._remote_spring_checkbox = QCheckBox(t("explorer.spring_mode"))
        self._remote_spring_checkbox.setToolTip(t("explorer.spring_tooltip"))
        self._remote_spring_checkbox.setStyleSheet(self._remote_split_checkbox.styleSheet())
        self._remote_spring_checkbox.setChecked(bool(getattr(self, '_spring_mode_enabled', False)))
        self._remote_spring_checkbox.stateChanged.connect(self._on_spring_mode_toggled)
        rh_layout.addWidget(self._remote_spring_checkbox)

        hide_btn = QPushButton("×")
        hide_btn.setFixedSize(24, 24)
        hide_btn.setStyleSheet("""
            QPushButton { background-color: transparent; color: #888; border: none; font-size: 16px; }
            QPushButton:hover { color: #eaeaea; }
        """)
        hide_btn.clicked.connect(self._toggle_remote_panel)
        rh_layout.addWidget(hide_btn)

        layout.addWidget(self._remote_header)

        # RemoteExplorerPanel 本体推迟到首次打开再建（见 _ensure_remote_panel）

        # 用竖直 QSplitter 包住远程树，以便上下分屏时把编辑器放到树下方
        # （编辑器 editor_area 为共享单例，按需在 remote_splitter / main_splitter 间移动）
        self.remote_splitter = QSplitter(Qt.Orientation.Vertical)
        self.remote_splitter.setHandleWidth(3)
        self.remote_splitter.setStyleSheet("""
            QSplitter::handle { background-color: #3d3d5c; }
            QSplitter::handle:hover { background-color: #667eea; }
        """)
        self.remote_splitter.setSizes([400, 0])
        self.remote_splitter.splitterMoved.connect(lambda *_: self._capture_remote_layout())
        layout.addWidget(self.remote_splitter)

    def _ensure_remote_panel(self):
        """首次需要时才构造 RemoteExplorerPanel 并接线；之后直接返回已建实例。"""
        panel = getattr(self, 'remote_panel', None)
        if panel is not None:
            return panel
        from remote_explorer_widget import RemoteExplorerPanel
        current_theme = self.THEMES.get(self.current_theme, self.THEMES["午夜黑"])
        panel = RemoteExplorerPanel(theme=current_theme)
        self.remote_panel = panel
        self._apply_file_browser_font(panel)
        self.remote_splitter.insertWidget(0, panel)
        if not (hasattr(self, 'editor_area') and self.editor_area.isVisible()):
            self.remote_splitter.setSizes([400, 0])
        # 远程文件打开 → 注入到本地编辑器（透明处理远程保存）
        panel.file_open_requested.connect(self._open_remote_file_in_editor)
        # 连接成功后自动开一个 SSH 终端 tab
        panel.host_connected.connect(self._on_remote_host_connected)
        panel.error_occurred.connect(lambda message: self.statusbar.showMessage(message, 5000))
        # 右键 "在此处打开终端" → 同样开一个 SSH tab，且 cd 进指定目录
        panel.open_terminal_at.connect(self._open_ssh_terminal_tab)
        # 右键 "在新窗口中连接" → 新开一个独立窗口并 SSH 进该主机
        panel.open_in_new_window.connect(self._open_ssh_in_new_window)
        action = self.shortcut_actions["switch_remote_view"]
        panel.set_view_action(action)
        return panel

    def _switch_remote_view(self):
        """从键盘进入 Remote，或在当前文件树与主机列表间切换。"""
        if not self.remote_panel_visible:
            self._toggle_remote_panel()
        else:
            self.remote_panel._toggle_hosts_view()
        self.remote_panel.focus_current_view()

    def _sync_remote_toggle_tooltip(self):
        action = self.shortcut_actions["toggle_remote"]
        shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        label = t("shortcuts.act.toggle_remote")
        self.remote_toggle_btn.setToolTip(f"{label} ({shortcut})" if shortcut else label)

    def _toggle_remote_panel(self, *, focus_view=False, sync_visibility=True):
        """切换 Remote Explorer 面板显示（与 Explorer / Git 互斥）"""
        self.remote_panel_visible = not getattr(self, 'remote_panel_visible', False)
        if hasattr(self, 'remote_toggle_btn'):
            self.remote_toggle_btn.setChecked(self.remote_panel_visible)

        if self.remote_panel_visible:
            # 隐藏 Explorer / Git
            if self.explorer_panel_visible:
                self.explorer_panel_visible = False
                self.explorer_toggle_btn.setChecked(False)
                self.explorer_panel_container.hide()
            if self.git_panel_visible:
                self.git_panel_visible = False
                self.git_toggle_btn.setChecked(False)
                self.git_panel_container.hide()
                self._hide_git_diff()  # 切到 Remote 时若在看 diff，回到终端

            self._ensure_remote_panel()
            self.remote_panel_container.show()
            self.left_panel_container.show()

            # 若之前有打开的文件，按 Side-by-Side 偏好恢复编辑器位置（与 Explorer 一致）
            if not self.editor_area.isHidden() and self._editor_has_any_file():
                self._show_editor_in_current_layout()
            else:
                self._home_editor_hidden()
        else:
            # 有打开文件（含远程文件）时编辑器不消失——在 hide 容器前判断,
            # 内嵌在 remote_splitter 里的迁到 main_splitter 继续显示
            keep_editor = (hasattr(self, 'editor_area')
                           and self.editor_area.isVisible()
                           and self._editor_has_any_file())
            self.remote_panel_container.hide()
            if keep_editor:
                if self.main_splitter.indexOf(self.editor_area) < 0:
                    self._place_editor_in_main_splitter()
            else:
                # 没有打开文件：收回默认家，避免遗留在隐藏的 remote_splitter 内
                self._home_editor_hidden()
            if not self.explorer_panel_visible and not self.git_panel_visible:
                self.left_panel_container.hide()

        if focus_view and self.remote_panel_visible:
            self.remote_panel.focus_current_view()

        self._sync_embedded_nav()
        self._update_splitter_sizes()
        self._reconcile_spring_after_layout_change()
        QTimer.singleShot(0, self._flush_terminal_resizes)
        self._sidebar_panel_toggled('remote', sync_visibility)

    def _on_remote_host_connected(self, host_config):
        """Remote 面板连上主机 → 默认自动开一个 SSH 终端 tab。

        但「扩展远程终端到新窗口」时，被扩展的终端已经在新窗口里了，会先置
        _skip_auto_ssh_tab_once，让这一次只连 Remote 文件树、不再多开一个终端。
        """
        if self._skip_auto_ssh_tab_once:
            self._skip_auto_ssh_tab_once = False
            return
        self._open_ssh_terminal_tab(host_config, None)

    def _auto_connect_remote_in_window(self, new_window, host_config):
        """让新窗口的 Remote 面板自动连到 host_config（扩展远程终端到新窗口时用）。

        抑制一次「连上后自动开 SSH 终端」——被扩展的终端已经在新窗口里。
        延迟到窗口初始化稳定后再连。"""
        # 把原窗口已缓存的密码带给新窗口，避免自动连 SFTP 时再弹一次密码框
        try:
            pw = self._ensure_remote_panel().get_cached_password(host_config)
            new_window._ensure_remote_panel().prime_cached_password(host_config, pw)
        except Exception:
            logger.debug("_auto_connect_remote_in_window: suppressed exception", exc_info=True)

        def _go():
            if sip.isdeleted(new_window):
                return
            try:
                if not getattr(new_window, 'remote_panel_visible', False):
                    new_window._toggle_remote_panel()
                new_window._skip_auto_ssh_tab_once = True
                new_window.remote_panel._connect_to(host_config)
            except Exception as e:
                try:
                    new_window.statusbar.showMessage(
                        f"Remote connect failed: {e}", 5000)
                except Exception:
                    logger.debug("_go: suppressed exception", exc_info=True)
        QTimer.singleShot(120, _go)

    # ---------- SSH 标签里粘贴的图片：传到远端再敲路径 ----------

    REMOTE_PASTE_SUBDIR = ".images"

    # ---- 这个终端现在连着哪台远端？----

    @staticmethod
    def _list_processes():
        """Read the process tree. Fetch full arguments only for the selected SSH client."""
        if sys.platform.startswith("linux"):
            rows = _linux_processes()
            if rows:
                return rows
        import subprocess
        try:
            out = subprocess.run(['ps', '-axo', 'pid=,ppid=,comm='],
                                 capture_output=True, text=True, errors='replace', timeout=3).stdout
        except Exception:
            return []
        rows = []
        for line in out.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 2:
                continue
            try:
                rows.append((int(parts[0]), int(parts[1]), parts[2] if len(parts) > 2 else ""))
            except ValueError:
                continue
        return rows

    @classmethod
    def _ssh_args_under(cls, shell_pid, processes=None, *, foreground_group=None):
        """Find an SSH process under the shell, optionally in the PTY foreground job."""
        if not shell_pid:
            return None
        rows = cls._list_processes() if processes is None else processes
        children = {}

        def is_ssh(pid, args):
            exe = args.split(None, 1)[0] if args else ""
            if os.path.basename(exe) != 'ssh':
                return False
            if foreground_group is None:
                return True
            try:
                return os.getpgid(pid) == foreground_group
            except OSError:
                return False  # The process exited after the snapshot.

        for pid, ppid, args in rows:
            if pid == shell_pid and is_ssh(pid, args):
                return args if processes is not None else _ssh_process_args(pid)
            children.setdefault(ppid, []).append((pid, args))
        if foreground_group == shell_pid:
            return None  # The shell owns the prompt; descendants can be background jobs.
        stack = [shell_pid]
        seen = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            for pid, args in children.get(cur, []):
                if is_ssh(pid, args):
                    return args if processes is not None else _ssh_process_args(pid)
                stack.append(pid)
        return None

    def _known_remote_hosts(self):
        panel = getattr(self, 'remote_panel', None)
        if panel is None:
            return []
        return list(getattr(panel, '_hosts', []) or []) + list(getattr(panel, '_extra_hosts', []) or [])

    @staticmethod
    def _match_host_for_ssh_args(args, hosts, preferred=None):
        """Match OpenSSH client options and destination, ignoring the remote command."""
        # OpenSSH accepts client options on either side of the destination,
        # but stops interpreting options once the remote command begins.
        options = "46AaCfGgKkMNnqsTtVvXxYyB:b:c:D:E:e:F:I:i:J:L:l:m:O:o:p:P:Q:R:S:W:w:"
        try:
            tokens = shlex.split(args)
            if not tokens or os.path.basename(tokens[0]) != "ssh":
                return None
            before, rest = getopt.getopt(tokens[1:], options)
            if not rest:
                return None
            destination = rest[0]
            after, _ = getopt.getopt(rest[1:], options)
            user, _, name = destination.rpartition("@")
            port = None
            if destination.startswith("ssh://"):
                from urllib.parse import urlsplit, unquote
                uri = urlsplit(destination)
                name, user, port = uri.hostname, unquote(uri.username or ""), uri.port
        except (ValueError, getopt.GetoptError):
            return None

        settings = {}
        identity = ([("-l", user)] if user else []) + ([("-p", str(port))] if port else [])
        for key, value in before + identity + after:
            if key == "-o":
                pair = re.split(r"\s*=\s*|\s+", value.strip(), maxsplit=1)
                if len(pair) == 2:
                    settings.setdefault(pair[0].lower(), pair[1])
            elif key == "-S":
                settings["controlpath"] = value
            elif key in ("-p", "-l"):
                settings.setdefault("port" if key == "-p" else "user", value)

        ordered = ([preferred] if preferred is not None else []) + [
            h for h in hosts if h != preferred]
        ctl = settings.get("controlpath")
        if ctl:
            import ssh_control
            for host in ordered:
                if ctl == ssh_control.control_path_for(host):
                    return host

        user = settings.get("user")
        try:
            port = int(settings["port"]) if "port" in settings else None
        except ValueError:
            return None
        candidates = [h for h in ordered if (not user or h.user == user)
                      and (port is None or h.port == port)
                      and ("hostname" not in settings or h.hostname == settings["hostname"])]
        for host in candidates:
            if host.alias == name:
                return host
        matches = [h for h in candidates if h.hostname == name]
        return matches[0] if len(matches) == 1 else None

    def _ssh_host_for_terminal(self, term):
        """term 里此刻正跑着的 ssh 连的是哪台已知主机；不在 ssh 里返回 None。

        以前只认标签打开时记下的 _ssh_host_config：手敲 `ssh xxx`、重启恢复的
        标签、ssh 已退出回到本地 shell 这些情况全判错。现在看进程：shell 的
        子孙里有 ssh 才算，再拿它的命令行对到 Remote 面板里的主机。
        """
        backend = getattr(term, '_backend', None)
        shell_pid = getattr(backend, '_child_pid', None)
        args = self._ssh_args_under(shell_pid)
        if not args:
            return None
        preferred = getattr(term, '_ssh_host_config', None)
        return self._match_host_for_ssh_args(args, self._known_remote_hosts(), preferred)

    def _remote_session_for_host(self, host_config):
        """能往这台机器传文件的会话：Remote 面板正连着它 → 面板会话；
        否则这台机器有活着的 ssh 主连接（MFA 登录留下的）→ 临时起一条复用
        主连接的会话（不用输码）；都没有 → None。"""
        panel = getattr(self, 'remote_panel', None)
        sess = getattr(panel, '_session', None) if panel is not None else None
        try:
            if sess is not None and sess.is_connected() \
                    and sess.host_config.alias == host_config.alias:
                return sess
        except Exception:
            pass
        cache = getattr(self, '_upload_sessions', None)
        if cache is None:
            cache = self._upload_sessions = {}
        adhoc = cache.get(host_config.alias)
        if adhoc is not None and self._upload_session_usable(host_config.alias, adhoc):
            return adhoc
        import ssh_control
        if ssh_control.is_supported() and ssh_control.master_socket_exists(host_config):
            # 缓存里那条已经死了（主连接陈旧、上次连接失败）：先真正关掉——
            # 它带 parent 被 C++ 持有，不 disconnect 的话 executor 线程永不回收
            old = cache.pop(host_config.alias, None)
            if old is not None:
                try:
                    old.disconnect()
                except Exception:
                    logger.debug("_remote_session_for_host: old session disconnect failed",
                                 exc_info=True)
            adhoc = ssh_control.ControlMasterSession(host_config, parent=self)
            adhoc.connected.connect(self._on_upload_session_connected)
            adhoc.connect_failed.connect(self._on_upload_session_failed)
            adhoc.connect_async()      # 单工作线程：后面提交的上传排在连接之后
            cache[host_config.alias] = adhoc
            self._upload_connecting_set().add(host_config.alias)
            return adhoc
        return None

    def _upload_connecting_set(self) -> set:
        """还在连接中的临时会话别名集合（connected / connect_failed 到达前）。"""
        s = getattr(self, '_upload_connecting', None)
        if s is None:
            s = self._upload_connecting = set()
        return s

    def _upload_session_usable(self, alias: str, sess) -> bool:
        """缓存的临时会话能不能直接复用：已连上，或还在连接中。

        连接中的也复用——它的单工作线程会把这次上传排在连接之后。以前把
        is_alive()==False 一律当"死了"换新，连续粘两张图时第二次会把第一条
        正在连接的会话 disconnect（abort 杀掉在跑的 ssh），第一张图就传废了。
        """
        try:
            if sess.is_alive():
                return True
        except Exception:
            return False
        return alias in self._upload_connecting_set()

    def _on_upload_session_connected(self):
        """临时会话连上了：不再算"连接中"（之后靠 is_alive 判断）。"""
        sess = self.sender()
        cache = getattr(self, '_upload_sessions', None) or {}
        for alias, cached in list(cache.items()):
            if cached is sess:
                self._upload_connecting_set().discard(alias)

    def _on_upload_session_failed(self, msg: str):
        """粘图临时会话连不上（多半是主连接已死、socket 陈旧）：清缓存、关会话、
        状态栏提示一句。绑定方法槽，靠 sender() 认出是哪条会话。"""
        sess = self.sender()
        cache = getattr(self, '_upload_sessions', None) or {}
        for alias, cached in list(cache.items()):
            if cached is not sess:
                continue
            cache.pop(alias, None)
            self._upload_connecting_set().discard(alias)
            try:
                cached.disconnect()
            except Exception:
                logger.debug("_on_upload_session_failed: disconnect failed", exc_info=True)
            logger.warning(f"[RemotePaste] ad-hoc session for {alias} failed: {msg}")
            try:
                self.statusbar.showMessage(
                    t("status.remote_paste_session_failed", host=alias, error=msg), 8000)
            except Exception:
                logger.debug("_on_upload_session_failed: statusbar unavailable",
                             exc_info=True)

    def _upload_pasted_media_for_terminal(self, term, local_path: str, request=None) -> bool:
        """把本地粘贴的文件传到 term 所连的远端。

        返回 True 表示已接手：结果一律经 term.remote_upload_done 回到 GUI 线程
        （成功敲远端路径；不在 ssh 里、传不了、用户不想连 → 远端路径为空，
        终端退回敲本地路径）。文件检查和 ssh 探测都在后台执行。

        先在工作线程里做 ssh 探测（要起一次 ps，机器忙时能等上几秒，不能卡
        GUI），回到 GUI 线程再对主机、找会话、排上传：目录取 Remote 面板当前
        浏览的目录下的 .images/（面板一般停在项目目录；Claude Code 读项目目录
        以外的文件要多点一次授权）。面板没连着这台机器也没有主连接可复用时，
        问用户一句要不要连上再传（见 _offer_connect_for_paste）。
        """
        backend = getattr(term, '_backend', None)
        shell_pid = getattr(backend, '_child_pid', None)
        relay = self._paste_probe_relay()

        def _probe():
            if request is not None and request.cancelled:
                return
            try:
                # 网络挂载点上的 stat 也可能阻塞，不能在 GUI 线程先检查文件。
                args = self._ssh_args_under(shell_pid) if os.path.isfile(local_path) else None
            except Exception:
                logger.debug("[RemotePaste] ssh probe failed", exc_info=True)
                args = None
            if request is not None and request.cancelled:
                return
            try:
                relay.done.emit(term, args, local_path, request)
            except RuntimeError:
                pass  # 窗口已销毁：没人等这个结果了

        try:
            future = self._paste_probe_pool().submit(_probe)
        except Exception:
            logger.exception('[RemotePaste] could not queue host probe')
            self._paste_fallback(term, local_path, request)
            return True
        if request is not None:
            request.future = future
        return True

    def _paste_probe_relay(self):
        relay = getattr(self, '_paste_relay', None)
        if relay is None:
            relay = self._paste_relay = _PasteProbeRelay(self)
            relay.done.connect(self._on_paste_probe_done)
        return relay

    def _paste_probe_pool(self):
        pool = getattr(self, '_paste_probe_executor', None)
        if pool is None:
            pool = self._paste_probe_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="paste-probe")
        return pool

    @staticmethod
    def _paste_result(term, local_path: str, remote_path: str, request=None):
        try:
            if request is None:
                term.remote_upload_done.emit(local_path, remote_path)
            else:
                term._remote_paste_finished.emit(request, remote_path)
        except RuntimeError:
            pass

    @staticmethod
    def _paste_request_valid(term, request):
        try:
            if sip.isdeleted(term):
                return False
        except TypeError:
            pass
        return request is None or term._remote_paste_is_current(request)

    def _paste_fallback(self, term, local_path: str, request=None):
        """传不了：让终端敲本地路径（远端路径给空串）。"""
        self._paste_result(term, local_path, '', request)

    def _on_paste_probe_done(self, term, args, local_path: str, request=None):
        """ssh 探测回到 GUI 线程：对主机 → 找会话 → 排上传 / 引导连接 / 回退。"""
        if not self._paste_request_valid(term, request):
            return
        host = None
        if args:
            preferred = getattr(term, '_ssh_host_config', None)
            host = self._match_host_for_ssh_args(args, self._known_remote_hosts(), preferred)
        if host is None:
            self._paste_fallback(term, local_path, request)
            return
        sess = self._remote_session_for_host(host)
        if sess is None:
            self._offer_connect_for_paste(term, host, local_path, request)
            return
        self._start_paste_upload(term, host, sess, local_path, request)

    def _ask_connect_for_paste(self, host) -> bool:
        """没有可用会话：问一句「连接 {host} 并上传？」。True = 连。"""
        from PyQt6.QtWidgets import QWidget
        from message_box import MessageBox as QMessageBox
        box = QMessageBox(self if isinstance(self, QWidget) else None)
        box.setWindowTitle(t("remote_paste.connect_title"))
        box.setText(t("remote_paste.connect_msg", host=host.alias))
        box.setIcon(QMessageBox.Icon.Question)
        connect_btn = box.addButton(t("remote_paste.btn_connect"),
                                    QMessageBox.ButtonRole.AcceptRole)
        box.addButton(t("remote_paste.btn_local"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(connect_btn)
        box.exec()
        return box.clickedButton() is connect_btn

    _PASTE_CONNECT_TIMEOUT_MS = 60_000

    def _offer_connect_for_paste(self, term, host, local_path: str, request=None):
        """终端在 ssh 里、但面板没连着这台机器也没有主连接可复用。

        以前只在状态栏提示一句就退回本地路径，用户得自己去 Remote 面板连上
        再粘一次。现在问一句：同意就打开面板连过去，连上后把这张图补传一次；
        拒绝 / 取消登录框 / 连接失败 / 60s 没连上 → 和以前一样敲本地路径。
        """
        if not self._ask_connect_for_paste(host):
            try:
                self.statusbar.showMessage(
                    t("status.remote_paste_no_session", host=host.alias), 8000)
            except Exception:
                logger.debug("_offer_connect_for_paste: statusbar unavailable", exc_info=True)
            self._paste_fallback(term, local_path, request)
            return
        if not self._paste_request_valid(term, request):
            return
        panel = self._ensure_remote_panel()
        if not getattr(self, 'remote_panel_visible', False):
            self._toggle_remote_panel()

        state = {'done': False}
        timer = QTimer(self)
        timer.setSingleShot(True)

        def _finish(ok: bool):
            if state['done']:
                return
            state['done'] = True
            timer.stop()
            timer.deleteLater()
            for sig, slot in conns:
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
            if not ok:
                self._skip_auto_ssh_tab_once = False   # 没连上：别把下次真正的连接也压掉
            if not self._paste_request_valid(term, request):
                return
            if ok:
                sess = self._remote_session_for_host(host)
                if sess is not None:
                    self._start_paste_upload(term, host, sess, local_path, request)
                    return
            self._paste_fallback(term, local_path, request)

        def _on_connected(cfg):
            if getattr(cfg, 'alias', None) == host.alias:
                _finish(True)

        def _on_error(_msg):
            _finish(False)

        conns = [(panel.host_connected, _on_connected), (panel.error_occurred, _on_error)]
        for sig, slot in conns:
            sig.connect(slot)
        timer.timeout.connect(lambda: _finish(False))
        timer.start(self._PASTE_CONNECT_TIMEOUT_MS)
        # 终端本来就在这台机器的 ssh 里，连上面板后别再自动多开一个 SSH 标签
        self._skip_auto_ssh_tab_once = True
        try:
            panel._connect_to(host)
        except Exception as e:      # noqa: BLE001 — 连接起不来就当失败回退
            logger.warning(f"[RemotePaste] connect for paste failed: {e}")
            _finish(False)
            return
        if getattr(panel, '_session', None) is None:
            # _connect_to 回来面板没挂上会话：用户在登录框里取消了，没有半连接
            # 状态可等，立刻回退（不必干等 60s 超时）
            _finish(False)

    def _start_paste_upload(self, term, host, sess, local_path: str, request=None):
        """会话已就绪：把上传排到它的工作线程，结束后经 term.remote_upload_done 回 GUI。"""
        if not self._paste_request_valid(term, request):
            return
        panel = getattr(self, 'remote_panel', None)
        panel_sess = getattr(panel, '_session', None) if panel is not None else None
        base = None
        if panel_sess is sess:
            base = getattr(panel, '_current_path', None)
        remote_dir = None if base else self.REMOTE_PASTE_SUBDIR   # 没面板目录 → 远端家目录下 .images
        if base:
            remote_dir = posixpath.join(base, self.REMOTE_PASTE_SUBDIR)
        self.statusbar.showMessage(
            t("status.remote_paste_uploading", host=host.alias), 10000)

        def _job():
            if request is not None and request.cancelled:
                return ''
            alive = getattr(sess, 'is_alive', None)
            if callable(alive) and not alive():
                # 面板的 paramiko 会话：合盖/换网后 transport 闲置掉线、sftp 句柄
                # 还在，是最常见的状态——它的各操作本就自带自动重连，这里先显式
                # 重连一次再传（v1.31.0 曾在此一刀切拦下，粘图全退回本地路径）。
                # 与 mkdir/upload 一样跑在会话自己的单工作线程上，重连不会并发。
                reconnect = getattr(sess, '_reconnect_or_fail_fast', None)
                if callable(reconnect):
                    reconnect()       # 连不上会抛（OTP 主机只试一次）→ 回退本地路径
                else:
                    # 临时 ControlMaster 会话：主连接死了没法自愈，别再
                    # home()→"/" 去 mkdir "/.images"，直接失败让终端回退敲本地路径
                    raise RuntimeError(f"session to {host.alias} is not connected")
            rdir = remote_dir
            if not posixpath.isabs(rdir):
                rdir = posixpath.join(sess.home() or "/", rdir)
            # 同名文件可能来自不同本地目录；每次粘贴使用独立远端文件，
            # 防止覆盖此前已交给 CLI 的图片。
            name = request.upload_name if request is not None else os.path.basename(local_path)
            rpath = posixpath.join(rdir, name)
            try:
                sess.mkdir(rdir)
            except Exception:
                pass  # 目录已存在（paramiko 的 sftp.mkdir 对已有目录会抛）
            sess.upload(local_path, rpath)
            try:
                sess.invalidate_cache(rdir)
            except Exception:
                pass  # 缓存失效只是锦上添花
            return rpath

        try:
            fut = sess.submit(_job)
        except Exception:
            logger.exception('[RemotePaste] could not queue upload')
            self._paste_fallback(term, local_path, request)
            return
        if request is not None:
            request.future = fut

        def _done(f):
            if request is not None and request.cancelled:
                return
            try:
                result = f.result()
            except Exception as e:
                logger.warning(f"[RemotePaste] upload failed: {e}")
                result = ""
            self._paste_result(term, local_path, result, request)
        fut.add_done_callback(_done)

    def _open_ssh_terminal_tab(self, host_config, remote_cd_path):
        """新开一个 tab 跑 ssh 到远端

        Args:
            host_config: ssh_session.HostConfig（用别名/host/user/port/key/proxyjump）
            remote_cd_path: 可选，连接后在远程 cd 到该目录；为 None 则去 $HOME
        """
        # 构造 ssh 命令：统一走 build_ssh_terminal_command（含 claude 相关
        # 环境注入——export 后 exec 登录 shell，远程 claude 与本地体验一致）
        from ssh_session import build_ssh_terminal_command, bastion_boot_line
        alias = host_config.alias
        # MFA 主机基本都是 JumpServer 式网关：它们不接受"远程命令"，递过去
        # 只会一片黑。这类主机只发 `ssh -tt <目标>`，让网关自己出 shell/菜单，
        # 环境注入与 cd 等 shell 出来后当用户输入补发。
        bastion = False
        auto = tmux = False
        try:
            bastion = bool(self._ensure_remote_panel()._is_mfa_host(alias))
            if not bastion:
                from ssh_recovery import preferences
                auto, tmux = preferences(host_config)
        except Exception:
            logger.debug("_open_ssh_terminal_tab: mfa host probe failed",
                         exc_info=True)

        # 标签名标记 SSH host
        tab_name = t("remote.terminal_tab_name", host=alias)
        # 若当前 tab 只有一个、且 shell 还没真正启动的空白终端，直接复用它，
        # 避免每次远程连接都新建一个 tab 造成浪费；否则新开一个 tab。
        cur_idx = self.tab_widget.currentIndex()
        cur_terms = self.tab_terminals.get(cur_idx, [])
        if cur_idx >= 0 and len(cur_terms) == 1 and not cur_terms[0].has_started():
            idx = cur_idx
            _page = self.tab_widget.widget(idx)
            if not getattr(_page, '_custom_tab_name', None):
                prefix = getattr(_page, "_api_title_prefix", "") or ""
                self.tab_widget.setTabText(idx, prefix + tab_name)
        else:
            idx = self._add_new_tab(tab_name=tab_name)
        page = self.tab_widget.widget(idx)
        if not getattr(page, "_custom_tab_name", None):
            page._translated_title = ("remote.terminal_tab_name", {"host": alias}, tab_name)
            page._stopped_suffix = None
        elif getattr(page, "_stopped_suffix", None):
            title = self.tab_widget.tabText(idx).removesuffix(page._stopped_suffix)
            self.tab_widget.setTabText(idx, title)
            page._stopped_suffix = None
        # 获取这个 tab 的第一个终端，启动 ssh
        terms = self.tab_terminals.get(idx, [])
        if not terms:
            return
        term = terms[0]
        # 记下这个终端连的是哪台远端，供「扩展为新窗口」时让新窗口的 Remote
        # 面板自动连到同一主机（比解析标题可靠——标题可被「重命名标签」改掉）。
        term._ssh_host_config = host_config
        self.tab_widget.setCurrentIndex(idx)
        self.active_terminal = term
        term.setFocus()
        # 复用当前 tab 时 currentChanged 不会触发，显式同步窗口标题 + 导航面板，
        # 确保 Navigator 立即显示这台新连上的远程主机。
        self._update_window_title_from_tab(idx)
        # 若用户刚在 Remote 面板里为该主机输入过密码，预置一次性自动回填，
        # 这样终端里的 ssh 密码提示就不用再输一遍。
        try:
            cached_pw = self._ensure_remote_panel().get_cached_password(host_config)
            if cached_pw:
                term.arm_password_autofill(cached_pw)
        except Exception:
            logger.debug("_open_ssh_terminal_tab: suppressed exception", exc_info=True)
        try:
            if auto or tmux:
                from ssh_recovery import SSHRecovery
                SSHRecovery(term, host_config, remote_cd_path, auto, tmux).launch()
            else:
                cmd_string = build_ssh_terminal_command(host_config, remote_cd_path, bastion=bastion)
                term._start_and_execute([cmd_string])
            # 标签页徽章：SSH 会话已启动 → 运行状态点
            self._refresh_tab_badge(idx)
            if bastion:
                self._send_bastion_boot_line(term, bastion_boot_line(remote_cd_path))
        except Exception as e:
            self.statusbar.showMessage(f"Failed to start SSH: {e}", 5000)

    def _send_bastion_boot_line(self, term, line: str, settle_ms: int = 1200):
        """堡垒机登录后，把环境注入 / cd 当作用户输入补发进去。

        远程命令递不进这类网关（递了就一片黑），只能等它把 shell 吐出来再敲。
        触发点是「远端来了第一段输出」而不是固定延时——堡垒机登录快慢差很多，
        定时器要么敲早了打进认证过程，要么白等。收到首段输出后再让子弹飞
        settle_ms，等登录横幅/菜单打完，然后敲一行。

        远端一直没输出就什么都不发（宁可不 cd，也别往未知状态里乱敲）。
        """
        if not line:
            return
        token = term._process_start_token
        if token is None:
            return
        state = {"done": False, "scheduled": False}

        def _cancel():
            state["done"] = True
            if sip.isdeleted(term):
                return
            for signal, callback in ((term._output_activity, _on_output),
                                     (term.session_ended, _cancel)):
                try:
                    signal.disconnect(callback)
                except (TypeError, RuntimeError):
                    pass

        def _is_current():
            return (not sip.isdeleted(term)
                    and term._process_start_token is token and term.is_running())

        def _send():
            if state["done"]:
                return
            try:
                if not _is_current():
                    _cancel()
                    return
                _cancel()
                term.send_text(line + "\n")
            except Exception:
                logger.debug("_send_bastion_boot_line: send failed", exc_info=True)

        def _on_output(_data):
            if state["done"] or state["scheduled"]:
                return
            if not _is_current():
                _cancel()
                return
            state["scheduled"] = True
            try:
                term._output_activity.disconnect(_on_output)
            except Exception:
                logger.debug("_send_bastion_boot_line: disconnect failed",
                             exc_info=True)
            QTimer.singleShot(settle_ms, _send)

        try:
            # 常规输出活动不依赖 API 服务器开启，也无需复制每块原始输出。
            term._output_activity.connect(_on_output)
            term.session_ended.connect(_cancel)
        except Exception:
            logger.debug("_send_bastion_boot_line: connect failed", exc_info=True)

    def _open_ssh_in_new_window(self, host_config):
        """新开一个独立窗口，并在其中完整连接该主机（Remote 右键「在新窗口中连接」）。

        走和普通 Connect 完全一样的链路：调用新窗口 Remote 面板的 _connect_to()，
        面板连上后会自动通过 host_connected 在新窗口里开 SSH 终端 tab。这样新窗口的
        Remote Explorer（SFTP 文件浏览）和终端都是连着的，而不是只有终端。
        """
        alias = getattr(host_config, 'alias', '') or 'SSH'
        host_class(self)._window_counter += 1
        window_title = (f"{t('remote.terminal_tab_name', host=alias)} "
                        f"- Smart Terminal #{host_class(self)._window_counter}")
        # 不传 initial_tab_data → 新窗口自建一个空白（未启动）tab，待连上后复用它跑 ssh
        new_window = host_class(self)(window_title=window_title,
                                      sidebar_width_snapshot=self._sidebar_width_snapshot())

        # 自动配色，方便和其它窗口区分
        try:
            new_window._set_window_color(self._get_available_window_color())
        except Exception:
            logger.debug("_open_ssh_in_new_window: suppressed exception", exc_info=True)

        # 把父窗口已缓存的密码带给新窗口（和「expand to new window」一致）。
        # 否则新窗口 _connect_to 会弹模态密码框——而新窗口此刻正与父窗口逐像素
        # 重合、且处于隐形对齐期，密码框会被盖住/吞掉，用户永远没法输入，后台
        # SSH 线程就一直卡在「Connecting…」。提前预置密码即可免去这次弹框。
        try:
            pw = self._ensure_remote_panel().get_cached_password(host_config)
            new_window._ensure_remote_panel().prime_cached_password(host_config, pw)
        except Exception:
            # 预置失败不致命（新窗口会自行弹密码框），但要记日志：
            # 曾因静默吞异常导致「SSH 密码框死锁」难以定位
            logger.exception("failed to prime cached SSH password for %s", alias)

        # 与「expand to new window」一致：新窗口直接与父窗口逐像素重合
        # （先继承父窗口尺寸，再隐形对齐后显形，见 _align_child_with_parent_geometry），
        # 而不是简单偏移 48px——后者会被 macOS 级联/约束推走、跟父窗口对不齐。
        try:
            new_window.resize(self.size())
        except Exception:
            logger.debug("_open_ssh_in_new_window: suppressed exception", exc_info=True)
        self._align_child_with_parent_geometry(new_window)
        new_window.raise_()
        new_window.activateWindow()
        self._track_detached_window(new_window)

        # 等窗口初始化 / 首次显示稳定后再连接
        def _connect_after_init():
            if sip.isdeleted(new_window):
                return
            try:
                # 父窗口未连接时这里会弹模态密码/passphrase 框。必须保证此刻新窗口
                # 已经显形（不在隐形对齐期）、且在最上层，否则密码框会被压在窗口下
                # 看不见，用户无法输入，后台 SSH 线程就一直卡在「Connecting…」。
                # 这里在连接前强制把窗口显形并置顶，不依赖对齐循环的显形时机。
                try:
                    op = getattr(new_window, '_window_opacity', 100)
                    if not (isinstance(op, int) and 10 <= op <= 100):
                        op = 100
                    new_window.setWindowOpacity(op / 100.0)
                    new_window.raise_()
                    new_window.activateWindow()
                except Exception:
                    logger.debug("_connect_after_init: suppressed exception", exc_info=True)
                # 显示新窗口的 Remote 面板，让用户看到连上的文件树
                if not getattr(new_window, 'remote_panel_visible', False):
                    new_window._toggle_remote_panel()
                # 完整连接：连上 Remote Explorer，并经 host_connected 自动开 SSH 终端
                new_window.remote_panel._connect_to(host_config)
            except Exception as e:
                new_window.statusbar.showMessage(f"Failed to connect: {e}", 5000)
        # 稍微延后：让对齐循环前期密集的 setGeometry（~前 8 个 30ms tick）基本
        # 收敛、窗口稳定下来后再连接，避免密码框弹出时还在被反复挪动/压窄。
        QTimer.singleShot(280, _connect_after_init)

    @staticmethod
    def _remote_editor_connections(pane, panel):
        sync = panel.file_sync
        return (
            (pane.remote_save_requested, sync.save),
            (pane.remote_file_loaded, sync.remember_editor_baseline),
            (sync.state_changed, pane.set_remote_sync_state),
            (pane.remote_sync_retry, sync.retry),
            (pane.remote_sync_compare, sync.compare),
            (pane.remote_sync_resolved, sync.resolve),
            (sync.comparison_ready, pane.show_remote_comparison),
        )

    def _connect_remote_editor(self, pane, panel):
        """One save subscription per pane, independent of file switches."""
        previous = getattr(pane, '_remote_sync_panel', None)
        if previous is panel:
            return
        if previous is not None:
            try:
                for signal, slot in self._remote_editor_connections(pane, previous):
                    try:
                        signal.disconnect(slot)
                    except (TypeError, RuntimeError):
                        pass  # Connection or previous panel already gone.
            except RuntimeError:
                pass  # Previous panel's C++ object has been destroyed.
        for signal, slot in self._remote_editor_connections(pane, panel):
            signal.connect(slot)
        pane._remote_sync_panel = panel

    def _open_remote_file_in_editor(self, host_alias: str, remote_path: str,
                                      local_temp_path: str, session):
        """远程 Explorer 双击文件后由本方法打开编辑器，并把保存事件转换成上传"""
        if not hasattr(self, 'editor_area'):
            return
        panel = self._ensure_remote_panel()
        panel.file_sync.prepare_async(
            local_temp_path, host_alias, remote_path, session,
            lambda: self._open_prepared_remote_editor(host_alias, remote_path, local_temp_path, session, panel),
            request_key=(id(self), 'editor'))

    def _open_prepared_remote_editor(self, host_alias, remote_path, local_temp_path, session, panel):
        pane = self.editor_area.active_pane
        background = panel.latest_editor_open not in (None, local_temp_path) and pane is not None and bool(pane.get_current_file())
        if background:
            pane.add_background_file_tab(local_temp_path)
        elif not self.editor_area.open_file_in_active(local_temp_path):
            panel.file_sync.unregister(local_temp_path)
            return
        panel.file_sync.register(local_temp_path, host_alias, remote_path, session,
                                 baseline_hash=None if background else pane._disk_content_hash, recover=False)
        self._connect_remote_editor(pane, panel)
        panel.file_sync.track_editor(pane, local_temp_path)
        pane.set_remote_location(local_temp_path, host_alias, remote_path)
        pane.set_remote_sync_state(local_temp_path, *panel.file_sync.state(local_temp_path))

        if background:
            return

        self._show_editor_in_current_layout()

        # 弹簧模式下打开远程文件：自动把编辑器展宽（与本地 Explorer 一致）
        if self._spring_applicable():
            self._apply_spring('editor')
