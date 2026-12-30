"""终端键盘输入层 mixin（从 terminal_widget.py 拆出，行为不变）

TerminalWidget 的按键/输入法/焦点/粘贴方法集合，纯方法搬迁：
- keyPressEvent / event / inputMethodEvent / inputMethodQuery /
  focusInEvent / focusOutEvent：按键→转义序列、IME 组合、焦点上报
- _paste_from_clipboard(_macos/_qt) / _paste_clipboard_data_macos_native /
  _write_paste / _prepare_paste_text / _is_bracketed_paste_enabled /
  _image_save_dir：粘贴文本与图片（bracketed paste、macOS 原生剪贴板）
- send_text / arm_password_autofill / _maybe_autofill_password：外部注入
  文本与 SSH 密码自动填充

状态（_ime_preedit、_pending_password 等）仍由 TerminalWidget.__init__
初始化并持有；本 mixin 不可独立实例化。
"""

import os
import re
import sys
import shlex
import json
import uuid
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QKeyEvent, QKeySequence
from PyQt6.QtWidgets import QApplication

from app_logging import get_logger

logger = get_logger(__name__)


_CLIPBOARD_PASTE_ACTION = object()


class _MacPasteboard:
    _TEXT_SCRIPT = """
ObjC.import('AppKit');
var text = $.NSPasteboard.generalPasteboard.stringForType($.NSPasteboardTypeString);
JSON.stringify(ObjC.unwrap(text) || '');
"""

    @classmethod
    def text(cls):
        # A remote provider may take tens of seconds. Ask for plain text only,
        # and preserve whitespace, including trailing newlines, via JSON.
        import subprocess
        try:
            result = subprocess.run(
                ['/usr/bin/osascript', '-l', 'JavaScript', '-e', cls._TEXT_SCRIPT],
                capture_output=True, timeout=30, check=True)
        except FileNotFoundError:
            result = subprocess.run(
                ['/usr/bin/pbpaste', '-Prefer', 'txt'], capture_output=True,
                env=dict(os.environ, LC_ALL='en_US.UTF-8'), timeout=30, check=True)
            return result.stdout.decode('utf-8')
        return json.loads(result.stdout)


@dataclass(eq=False)
class _ClipboardPasteContext:
    token: object
    generation: int
    captured: bool = False
    cancelled: bool = False


@dataclass(eq=False)
class _RemotePasteRequest:
    local_path: str
    prefix: str
    suffix: str
    backend: object
    epoch: int
    ready: bool = False
    remote_path: str = ''
    cancelled: bool = False
    future: object = None
    upload_name: str = ''

    def __post_init__(self):
        self.upload_name = uuid.uuid4().hex + Path(self.local_path).suffix


@dataclass(eq=False)
class _ImageSaveRequest:
    source: object
    image: object
    candidates: list
    backend: object
    epoch: int
    ready: bool = False
    path: object = None
    cancelled: bool = False
    future: object = None


def _image_directory(candidates):
    import tempfile
    for directory in candidates:
        try:
            directory.mkdir(exist_ok=True)
            return directory
        except OSError:
            continue
    return Path(tempfile.gettempdir())


def _remove_paste_file(path):
    if path is not None:
        try:
            os.unlink(path)
        except OSError:
            pass


def _save_paste_image(request):
    """只做文件操作和 QImage 编码；不读取控件、不发送终端输入。"""
    import shutil
    import tempfile
    target = result = None
    try:
        if request.cancelled:
            return None
        if request.source and os.path.getsize(request.source) == 0:
            return None
        directory = _image_directory(request.candidates)
        fd, target = tempfile.mkstemp(prefix='paste_', suffix='.png', dir=directory)
        os.close(fd)
        if request.source:
            try:
                shutil.move(request.source, target)
                result = target
            except OSError:
                result = request.source  # 已编码的临时图片仍可直接使用
        elif request.image.save(target, 'PNG'):
            result = target
        return None if request.cancelled else result
    except Exception:
        logger.warning('Could not save clipboard image', exc_info=True)
        return None
    finally:
        for path in (request.source, target):
            if path and (request.cancelled or path != result):
                _remove_paste_file(path)


@dataclass(eq=False)
class _PasteThumbnail:
    path: str | None
    image: object = None
    seen: bool = False
    deleting: bool = False


class TerminalInputMixin:
    """TerminalWidget 的键盘/输入法/粘贴方法集合（见模块 docstring）"""

    _PASTE_DRAIN_MAX_ACTIONS = 64
    _PASTE_DRAIN_BUDGET_S = .004

    _input_tail = 0
    _recording_input = False
    _input_origin = None

    def _reset_input_line(self):
        self.input_buffer = ''
        self._input_tail = 0
        self._input_origin = None

    def set_input_recording(self, enabled):
        # Reset only our line estimate. Never send a clear-line key to the child.
        self._recording_input = enabled
        self._reset_input_line()

    def _begin_input_line(self):
        if not self._recording_input or self.input_buffer or self._input_origin is not None:
            return
        self._input_origin = None
        if self._screen_lock.acquire(blocking=False):
            try:
                screen = self.screen
                # Never treat pre-existing text under the cursor as an echo.
                existing = screen.buffer[screen.cursor.y].get(screen.cursor.x)
                if not screen._in_alt_screen and (not existing or existing.data == ' '):
                    self._input_origin = (id(screen), screen.columns,
                                          screen._total_history_lines + screen.cursor.y,
                                          screen.cursor.x)
            finally:
                self._screen_lock.release()

    def _confirmed_input(self):
        """Only index a visible, echoed line. Never infer visibility from a prompt."""
        text = self.input_buffer
        if not text.strip():
            return None
        if not self._recording_input:
            return text
        if sys.platform != 'win32':
            fd = getattr(self._backend, '_master_fd', None)
            if isinstance(fd, int):
                import termios
                try:
                    flags = termios.tcgetattr(fd)[3]
                except (termios.error, OSError, ValueError):
                    return None
                # Readline and ZLE implement their own echo in noncanonical mode.
                if flags & termios.ICANON and not flags & termios.ECHO:
                    return None
        origin = self._input_origin
        if origin is None or not self._screen_lock.acquire(blocking=False):
            return None
        try:
            screen = self.screen
            identity, width, absolute_row, col = origin
            row = absolute_row - screen._total_history_lines
            if (id(screen) != identity or width != screen.columns or screen._in_alt_screen
                    or not 0 <= row <= screen.cursor.y < screen.lines):
                return None
            # The cursor may be inside the line after a correction.
            parts = []
            while row < screen.lines:
                line = screen.buffer[row]
                parts.append(''.join(cell.data if (cell := line.get(i)) else ' '
                                     for i in range(col, width)))
                if not getattr(line, 'soft_wrapped', False):
                    break
                row += 1
                col = 0
            visible = ''.join(parts).rstrip(' ')
            return visible if visible == text else None
        finally:
            self._screen_lock.release()

    def _insert_input(self, text):
        if self._input_tail:
            index = len(self.input_buffer) - self._input_tail
            self.input_buffer = self.input_buffer[:index] + text + self.input_buffer[index:]
        else:
            self.input_buffer += text

    def _edit_input(self, data):
        tail = self._input_tail
        index = len(self.input_buffer) - tail
        before, after = self.input_buffer[:index], self.input_buffer[index:]
        if data in (b'\x01', b'\x1b[H'):
            self._input_tail = len(self.input_buffer)
        elif data in (b'\x05', b'\x1b[F'):
            self._input_tail = 0
        elif data in (b'\x02', b'\x1b[D', b'\x1bOD'):
            self._input_tail = min(len(self.input_buffer), tail + 1)
        elif data in (b'\x06', b'\x1b[C', b'\x1bOC'):
            self._input_tail = max(0, tail - 1)
        elif data == b'\x15':
            self.input_buffer = after
        elif data == b'\x0b':
            self.input_buffer, self._input_tail = before, 0
        elif data == b'\x17':
            before = before.rstrip()
            end = len(before)
            while end and not before[end - 1].isspace():
                end -= 1
            self.input_buffer = before[:end] + after
        elif data == b'\x7f':
            self.input_buffer = before[:-1] + after
        elif data in (b'\x04', b'\x1b[3~') and tail:
            self.input_buffer = before + after[1:]
            self._input_tail -= 1

    def keyPressEvent(self, event: QKeyEvent):
        """处理键盘输入"""
        key = event.key()
        modifiers = event.modifiers()
        text = event.text()

        # 用户按键 = 已响应当前交互提示；重置签名，让下一个确认框
        # （哪怕页脚文案与上一个完全相同）也能再次点亮导航绿点。
        self._last_interaction_sig = None

        # 调试：Ctrl+Shift+D 导出 pyte 缓冲区到文件
        if (key == Qt.Key.Key_D and
            modifiers == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)):
            self._debug_dump_buffer()
            return

        # 调试：Ctrl+Shift+R 切换原始输出诊断捕获
        if (key == Qt.Key.Key_R and
            modifiers == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)):
            self.toggle_debug_capture()
            return

        # 物理 Ctrl+C 发送中断信号到终端（优先级最高）
        # macOS: 物理 Ctrl 对应 MetaModifier, Cmd 对应 ControlModifier
        # Windows/Linux: 物理 Ctrl 对应 ControlModifier
        if key == Qt.Key.Key_C:
            if sys.platform == 'darwin':
                # macOS: 检测物理 Ctrl 键 (MetaModifier)
                is_physical_ctrl = bool(modifiers & Qt.KeyboardModifier.MetaModifier)
                is_cmd = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
            else:
                # Windows/Linux: 检测物理 Ctrl 键 (ControlModifier)
                is_physical_ctrl = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
                is_cmd = False

            # 物理 Ctrl+C（不是 Cmd+C）且没有 Shift/Alt
            has_shift_or_alt = bool(modifiers & (Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.AltModifier))
            if is_physical_ctrl and not is_cmd and not has_shift_or_alt:
                # Windows/Linux: 有选中文本时执行复制，否则发送 SIGINT
                # macOS: 物理 Ctrl+C 始终发送 SIGINT（复制由 Cmd+C 处理）
                if sys.platform != 'darwin' and self._has_selection():
                    self._copy_selection_to_clipboard()
                elif self.is_starting():
                    self._startup_input.clear()
                    self._retryable_quick_commands.clear()
                elif self._backend is not None:
                    self._cancel_clipboard_probes()
                    self._reset_input_line()
                    self._write_to_backend(b'\x03')
                return

        # === GUI 快捷键（始终拦截，不发送到终端）===

        # Cmd+W / Ctrl+W: 关闭标签页
        if event.matches(QKeySequence.StandardKey.Close):
            self.close_tab_requested.emit()
            event.accept()
            return

        # Cmd+T / Ctrl+T: 新建标签页
        if event.matches(QKeySequence.StandardKey.AddTab):
            self.new_tab_requested.emit()
            event.accept()
            return

        # Ctrl+V / Cmd+V: 粘贴
        if event.matches(QKeySequence.StandardKey.Paste):
            self._paste_from_clipboard()
            event.accept()
            return

        # Ctrl+C / Cmd+C: 复制（仅在有选中文本时拦截，否则发送到终端）
        if event.matches(QKeySequence.StandardKey.Copy):
            self._copy_selection_to_clipboard()
            event.accept()
            return

        # Cmd+E (macOS) / Ctrl+E: 收起/展开文件编辑区 — 委托给主窗口
        # 注意：只匹配 Cmd(ControlModifier)，物理 Ctrl+E(MetaModifier) 仍发送到
        # 终端（readline 的「跳到行尾」\x05），二者互不干扰。
        if (modifiers & Qt.KeyboardModifier.ControlModifier
                and not (modifiers & (Qt.KeyboardModifier.MetaModifier
                                       | Qt.KeyboardModifier.AltModifier
                                       | Qt.KeyboardModifier.ShiftModifier))
                and key == Qt.Key.Key_E):
            main_win = self.window()
            if hasattr(main_win, '_toggle_editor_collapsed'):
                main_win._toggle_editor_collapsed()
                event.accept()
                return

        zoom_or_split = self._terminal_zoom_or_split(key, modifiers)
        if zoom_or_split is not None:
            zoom_or_split()
            event.accept()
            return

        # macOS: Cmd+Right/Left 跳到行末/行首
        if sys.platform == 'darwin':
            if (modifiers & Qt.KeyboardModifier.ControlModifier) and key == Qt.Key.Key_Right:
                if self.is_starting() or self._backend is not None:
                    if self._defer_terminal_key(event):
                        return
                    self._write_to_backend(b'\x05')
                event.accept()
                return
            if (modifiers & Qt.KeyboardModifier.ControlModifier) and key == Qt.Key.Key_Left:
                if self.is_starting() or self._backend is not None:
                    if self._defer_terminal_key(event):
                        return
                    self._write_to_backend(b'\x01')
                event.accept()
                return
            # Cmd+Down / Cmd+Up：跳到历史最底部/最顶部（与 macOS「跳到文末/文首」习惯一致；
            # 排除 Shift，为窗口级的切换快捷键留出组合键）
            if ((modifiers & Qt.KeyboardModifier.ControlModifier)
                    and not (modifiers & (Qt.KeyboardModifier.ShiftModifier
                                          | Qt.KeyboardModifier.AltModifier
                                          | Qt.KeyboardModifier.MetaModifier))
                    and key in (Qt.Key.Key_Down, Qt.Key.Key_Up)):
                if key == Qt.Key.Key_Down:
                    self.scroll_to_bottom()
                else:
                    self.scroll_offset = self._get_history_count()
                    self._invalidate_render_cache()
                event.accept()
                return

        # Alt(Option)+Up/Down：在命令输入行之间跳转（配合滚动条刻度回看长输出）。
        # 备用屏幕不拦截——TUI（vim/htop 等）可能用 Alt+方向键，原样透传。
        if (key in (Qt.Key.Key_Up, Qt.Key.Key_Down)
                and modifiers & Qt.KeyboardModifier.AltModifier
                and not (modifiers & (Qt.KeyboardModifier.ControlModifier
                                      | Qt.KeyboardModifier.ShiftModifier
                                      | Qt.KeyboardModifier.MetaModifier))
                and not getattr(self.screen, '_in_alt_screen', False)):
            self._jump_to_command_mark(-1 if key == Qt.Key.Key_Up else 1)
            event.accept()
            return

        # Escape 关闭搜索栏
        if key == Qt.Key.Key_Escape and self._search_bar and self._search_bar.isVisible():
            self._hide_search_bar()
            event.accept()
            return

        # Shift+PageUp/PageDown 滚动历史
        if modifiers == Qt.KeyboardModifier.ShiftModifier:
            history_lines = self._get_history_count()
            if key == Qt.Key.Key_PageUp:
                self.scroll_offset = min(self.scroll_offset + self.term_rows, history_lines)
                self._invalidate_render_cache()
                event.accept()
                return
            elif key == Qt.Key.Key_PageDown:
                self.scroll_offset = max(self.scroll_offset - self.term_rows, 0)
                self._invalidate_render_cache()
                event.accept()
                return
            elif key == Qt.Key.Key_Home:
                self.scroll_offset = history_lines
                self._invalidate_render_cache()
                event.accept()
                return
            elif key == Qt.Key.Key_End:
                self.scroll_offset = 0
                self._invalidate_render_cache()
                event.accept()
                return

        # === macOS 上 Cmd+A 始终触发全选（包括历史），便于复制终端内容 ===
        # Win/Linux 上保留 Ctrl+A 发送 \x01 给 shell（行首）这类终端语义
        if sys.platform == 'darwin' and event.matches(QKeySequence.StandardKey.SelectAll):
            self._select_all_content()
            event.accept()
            return

        # === macOS 上 Cmd+F 始终打开终端搜索（运行时也可用，便于翻日志/找报错）===
        # Cmd+F = ControlModifier，不与 shell 的物理 Ctrl+F（MetaModifier→\x06）冲突。
        # Win/Linux 的 StandardKey.Find = Ctrl+F 本身是 shell 的前进字符键，故运行时不抢占，
        # 仍由下方"终端未运行时"分支处理（进程退出后才用 Ctrl+F 搜索静态缓冲）。
        if sys.platform == 'darwin' and event.matches(QKeySequence.StandardKey.Find):
            self._show_search_bar()
            event.accept()
            return

        if self.is_starting():
            self._defer_terminal_key(event)
            return

        # === 终端未运行时的 GUI 快捷键 ===
        if self._backend is None or not getattr(self._backend, 'is_running', True):
            if (key in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and modifiers == Qt.KeyboardModifier.NoModifier and self._failed_process_start):
                self.start_process(*self._failed_process_start)
                event.accept()
                return
            if event.matches(QKeySequence.StandardKey.SelectAll):
                self._select_all_content()
                event.accept()
                return
            if event.matches(QKeySequence.StandardKey.Find):
                self._show_search_bar()
                event.accept()
                return
            if event.matches(QKeySequence.StandardKey.Save):
                self._save_to_file()
                event.accept()
                return
            return

        # === 以下所有按键都发送到终端 ===

        # 单独按下的修饰键（Cmd/Ctrl/Shift/Alt…）不产生终端输入，必须在
        # 「输入时滚到底部」之前拦掉：否则在历史区选中文本后按住 Cmd 准备
        # Cmd+C 复制时，第一下 Cmd 就把视图滚回底部、选区被滚走。
        if key in (Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Meta,
                   Qt.Key.Key_Alt, Qt.Key.Key_AltGr, Qt.Key.Key_CapsLock):
            event.accept()
            return

        if self._defer_terminal_key(event):
            return

        # 输入时自动滚动到底部（走整屏重绘路径，并同步滚动条）
        if self.scroll_offset > 0:
            self.scroll_to_bottom()

        data = b''
        self._begin_input_line()
        submitted_command = None
        record_mark = False

        # 检测物理 Ctrl 键按下（不包含 Shift/Alt）
        # macOS: 物理 Ctrl → MetaModifier, Cmd → ControlModifier
        # Windows/Linux: 物理 Ctrl → ControlModifier
        has_shift_or_alt = bool(modifiers & (Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.AltModifier))
        if sys.platform == 'darwin':
            is_physical_ctrl = bool(modifiers & Qt.KeyboardModifier.MetaModifier) and not bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        else:
            is_physical_ctrl = bool(modifiers & Qt.KeyboardModifier.ControlModifier) and not bool(modifiers & Qt.KeyboardModifier.MetaModifier)

        # 物理 Control 键按下（无 Shift/Alt）→ 全部发送到终端
        if is_physical_ctrl and not has_shift_or_alt:
            if key == Qt.Key.Key_C:
                # Ctrl+C 已在上方优先处理，这里作为兜底
                data = b'\x03'
            elif key == Qt.Key.Key_D:
                data = b'\x04'
            elif key == Qt.Key.Key_Z:
                data = b'\x1a'
            elif key == Qt.Key.Key_L:
                data = b'\x0c'
            elif key == Qt.Key.Key_A:
                data = b'\x01'
            elif key == Qt.Key.Key_E:
                data = b'\x05'
            elif key == Qt.Key.Key_K:
                data = b'\x0b'
            elif key == Qt.Key.Key_U:
                data = b'\x15'
            elif key == Qt.Key.Key_W:
                data = b'\x17'
            elif key >= Qt.Key.Key_A and key <= Qt.Key.Key_Z:
                data = bytes([key - Qt.Key.Key_A + 1])
        elif key == Qt.Key.Key_Return or key == Qt.Key.Key_Enter:
            # Shift+Enter: 发送换行符（用于多行输入，如 Claude Code）
            if modifiers & Qt.KeyboardModifier.ShiftModifier:
                data = b'\n'
            else:
                # 普通 Enter: 发送回车
                data = b'\r'
                submitted_command = self._confirmed_input()
                # 记录命令标记（Alt+↑/↓ 跳转 + 滚动条刻度）
                record_mark = True
        elif key == Qt.Key.Key_Backspace:
            data = b'\x7f'
        elif key == Qt.Key.Key_Tab:
            data = b'\t'
        elif key == Qt.Key.Key_Backtab:
            # Shift+Tab 发送反向制表符转义序列
            data = b'\x1b[Z'
        elif key == Qt.Key.Key_Escape:
            data = b'\x1b'
        elif key == Qt.Key.Key_Up:
            data = b'\x1bOA' if self.screen._decckm else b'\x1b[A'
        elif key == Qt.Key.Key_Down:
            data = b'\x1bOB' if self.screen._decckm else b'\x1b[B'
        elif key == Qt.Key.Key_Right:
            data = b'\x1bOC' if self.screen._decckm else b'\x1b[C'
        elif key == Qt.Key.Key_Left:
            data = b'\x1bOD' if self.screen._decckm else b'\x1b[D'
        elif key == Qt.Key.Key_Home:
            data = b'\x1b[H'
        elif key == Qt.Key.Key_End:
            data = b'\x1b[F'
        elif key == Qt.Key.Key_PageUp:
            data = b'\x1b[5~'
        elif key == Qt.Key.Key_PageDown:
            data = b'\x1b[6~'
        elif key == Qt.Key.Key_Delete:
            data = b'\x1b[3~'
        elif key == Qt.Key.Key_Insert:
            data = b'\x1b[2~'
        elif key == Qt.Key.Key_F1:
            data = b'\x1bOP'
        elif key == Qt.Key.Key_F2:
            data = b'\x1bOQ'
        elif key == Qt.Key.Key_F3:
            data = b'\x1bOR'
        elif key == Qt.Key.Key_F4:
            data = b'\x1bOS'
        elif text:
            data = text.encode('utf-8')

        if data:
            if not self._write_to_backend(data):
                self._cancel_clipboard_probes()
                event.accept()
                return
            if record_mark:
                self._reset_input_line()
            elif data == b'\n' and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._insert_input('\n')
            elif text and not is_physical_ctrl and data == text.encode('utf-8') and text.isprintable():
                self._insert_input(text)
            else:
                self._edit_input(data)
            if submitted_command is not None:
                self.input_recorded.emit(submitted_command)
            if record_mark:
                self._record_command_mark()
            # 用户按键 = 已在处理该终端 → 解除提醒静默，下一次事故重新提醒
            self._alert_muted_until = 0.0
            event.accept()

    def inputMethodEvent(self, event):
        """处理输入法输入（中文等）"""
        if not self._accepts_process_input():
            event.ignore()
            return
        # 处理预编辑文本（正在输入的拼音字母）
        preedit_string = event.preeditString()
        if self._preedit_string != preedit_string:
            self._preedit_string = preedit_string
            # 更新输入法候选框位置
            from PyQt6.QtGui import QGuiApplication
            from PyQt6.QtCore import Qt
            input_method = QGuiApplication.inputMethod()
            if input_method:
                input_method.update(Qt.InputMethodQuery.ImCursorRectangle)
            self.update()

        # 处理已确认提交的文本
        commit_string = event.commitString()
        if commit_string:
            self._commit_ime_text(commit_string)
            self._preedit_string = ''
        event.accept()

    def _commit_ime_text(self, text):
        if self.is_starting():
            self._startup_input.append(lambda: self._commit_ime_text(text))
            return
        if not self._accepts_process_input():
            return
        if self._defer_native_paste_input(lambda: self._commit_ime_text(text)):
            return
        self._begin_input_line()
        if self._write_to_backend(text.encode('utf-8')):
            self._insert_input(text)
        else:
            self._cancel_clipboard_probes()

    # 给 macOS 的菜单栏和命令面板保留应用快捷键，物理 Ctrl 仍交给 shell。
    _MENU_RESERVED_KEYS = (Qt.Key.Key_N, Qt.Key.Key_O)

    def _terminal_zoom_or_split(self, key, modifiers):
        if key not in (Qt.Key.Key_Equal, Qt.Key.Key_Plus, Qt.Key.Key_Minus, Qt.Key.Key_Underscore):
            return None
        command = Qt.KeyboardModifier.ControlModifier
        mods = modifiers & ~Qt.KeyboardModifier.KeypadModifier
        if mods not in (command, command | Qt.KeyboardModifier.ShiftModifier):
            return None
        if key in (Qt.Key.Key_Equal, Qt.Key.Key_Plus):
            action_id = 'zoom_in'
            shortcut = 'Ctrl+=' if key == Qt.Key.Key_Equal and mods == command else 'Ctrl++'
        elif key == Qt.Key.Key_Minus and mods == command:
            action_id, shortcut = 'zoom_out', 'Ctrl+-'
        else:
            action_id, shortcut = 'split_v', 'Ctrl+Shift+-'

        actions = getattr(self.window(), 'shortcut_actions', None)
        if actions is None:
            return {'zoom_in': self._zoom_in, 'zoom_out': self._zoom_out}.get(action_id)
        action = actions[action_id]
        return action.trigger if QKeySequence(shortcut) in action.shortcuts() else None

    def _is_menu_reserved_combo(self, key, modifiers) -> bool:
        if sys.platform != 'darwin':
            return False
        if key == Qt.Key.Key_K:
            return modifiers == Qt.KeyboardModifier.ControlModifier
        if key not in self._MENU_RESERVED_KEYS:
            return False
        is_cmd = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        is_physical_ctrl = bool(modifiers & Qt.KeyboardModifier.MetaModifier)
        return is_cmd and not is_physical_ctrl

    def event(self, event):
        """处理事件 - 确保特殊键不被Qt拦截"""
        if (event.type() in (QEvent.Type.UngrabMouse, QEvent.Type.WindowDeactivate,
                             QEvent.Type.Hide, QEvent.Type.FocusOut)
                and getattr(self, '_is_selecting', False)):
            self._interrupt_selection_drag()
        # 处理 ShortcutOverride 事件 - 告诉 Qt 我们要自己处理这些按键，不要当作快捷键
        if event.type() == QEvent.Type.ShortcutOverride:
            key_event = event
            key = key_event.key()
            modifiers = key_event.modifiers()

            # Honor window navigation and creation bindings even on terminal keys.
            if modifiers or key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                actions = getattr(self.window(), 'shortcut_actions', {})
                pressed = QKeySequence(key_event.keyCombination())
                if key == Qt.Key.Key_Backtab:
                    pressed = QKeySequence((modifiers | Qt.KeyboardModifier.ShiftModifier) | Qt.Key.Key_Tab)
                for action_id in ('toggle_navigator', 'search_windows', 'focus_tab_1', 'focus_tab_2', 'focus_tab_3',
                                  'prev_window', 'next_window', 'recent_window', 'prev_tab', 'next_tab',
                                  'new_terminal', 'new_tab', 'new_window', 'live_search', 'reopen_tab', 'check_pointer', 'background_sessions',
                                  *(name for name in actions if name.startswith('pane_'))):
                    action = actions.get(action_id)
                    if action is not None and pressed in action.shortcuts():
                        event.ignore()
                        return False

            # Cocoa can probe an unshifted menu shortcut even when Shift is held.
            # Resolve the actual key in keyPressEvent before invoking its action.
            if self._terminal_zoom_or_split(key, modifiers) is not None:
                event.accept()
                return True

            # Ctrl+字母键 需要发送到终端，不能被 Qt 快捷键系统拦截
            # 注意：macOS 上 Qt 会交换 Control 和 Command 键
            # 物理 Control 键 → MetaModifier, 物理 Command 键 → ControlModifier
            # 所以需要同时检查两者
            if (modifiers & Qt.KeyboardModifier.ControlModifier) or (modifiers & Qt.KeyboardModifier.MetaModifier):
                if Qt.Key.Key_A <= key <= Qt.Key.Key_Z and not self._is_menu_reserved_combo(key, modifiers):
                    event.accept()  # 接受事件，阻止 Qt 将其作为快捷键处理
                    return True

            # Tab 键也需要自己处理
            if key == Qt.Key.Key_Tab or key == Qt.Key.Key_Backtab:
                event.accept()
                return True

        if event.type() == QEvent.Type.KeyPress:
            key_event = event
            if key_event.key() == Qt.Key.Key_Tab or key_event.key() == Qt.Key.Key_Backtab:
                # 拦截Tab键，不让Qt用于焦点切换
                self.keyPressEvent(key_event)
                return True
        return super().event(event)

    def inputMethodQuery(self, query):
        """响应输入法查询"""
        from PyQt6.QtCore import Qt, QRect
        if query == Qt.InputMethodQuery.ImEnabled:
            return self._accepts_process_input()
        elif query == Qt.InputMethodQuery.ImCursorRectangle:
            # 返回光标位置，用于定位输入法候选框
            if self.screen and hasattr(self.screen, 'cursor'):
                cx = self.screen.cursor.x
                cy = self.screen.cursor.y
                x = int(self.PADDING + cx * self.char_width)
                y = int(self.PADDING + self._header_h + cy * self.char_height)
                return QRect(x, y, int(self.char_width), int(self.char_height))
        elif query == Qt.InputMethodQuery.ImFont:
            # 返回当前字体，用于输入法渲染
            return self.term_font
        elif query == Qt.InputMethodQuery.ImCursorPosition:
            # 返回光标在周围文本中的位置
            return len(self.input_buffer) - self._input_tail
        elif query == Qt.InputMethodQuery.ImSurroundingText:
            # 返回光标周围的文本
            return self.input_buffer
        elif query == Qt.InputMethodQuery.ImHints:
            # 返回输入法提示
            return Qt.InputMethodHint.ImhNone
        return super().inputMethodQuery(query)

    def focusInEvent(self, event):
        """获取焦点时更新输入法上下文"""
        super().focusInEvent(event)
        # Let Cocoa finish switching key windows before querying the IME.
        # Preedit events still update the candidate rectangle immediately.
        if sys.platform == 'darwin':
            self._ime_focus_timer.start(60)
        else:
            self._update_focused_ime()
        # 恢复光标闪烁
        self._resume_cursor_if_focused()
        self.cursor_visible = True
        self.update()

    def _update_focused_ime(self):
        if self._cleaned_up or not self.hasFocus() or not self._accepts_process_input():
            return
        input_method = QApplication.inputMethod()
        if input_method:
            input_method.update(Qt.InputMethodQuery.ImCursorRectangle)

    def focusOutEvent(self, event):
        """失去焦点时的处理"""
        self._ime_focus_timer.stop()
        super().focusOutEvent(event)
        if self.cursor_timer:
            self.cursor_timer.stop()
        # Cocoa already switches the native input context on window changes.
        # Resetting an idle context can synchronously reactivate the IME.
        if self._preedit_string or sys.platform != 'darwin':
            self._preedit_string = ''
            input_method = QApplication.inputMethod()
            if input_method:
                input_method.reset()
        self.update()

    def arm_password_autofill(self, password: str, timeout: float = 30.0):
        """为接下来的 ssh 密码提示预置一次性自动填充。

        Remote 面板连接时用户已输入过该主机密码（见 RemoteExplorerPanel），
        这里把它缓存到本终端，检测到 `password:` 提示就自动回填一次，避免重复输入。
        密码只留在内存、一次性使用、超时即作废。
        """
        import time as _time
        self._pending_ssh_password = password
        self._pending_ssh_password_deadline = _time.monotonic() + timeout

    # ssh 密码提示匹配：行尾出现 "password:" 或 "passphrase ...:"（忽略大小写）
    _RE_SSH_PWD_PROMPT = re.compile(r"(?:password|passphrase[^:\n]*):\s*$", re.IGNORECASE)

    def _maybe_autofill_password(self, text: str):
        """检测到 ssh 密码提示则自动回填缓存的密码（一次性）。"""
        pw = getattr(self, '_pending_ssh_password', None)
        if not pw:
            return
        import time as _time
        if _time.monotonic() > getattr(self, '_pending_ssh_password_deadline', 0):
            self._pending_ssh_password = None
            return
        if self._RE_SSH_PWD_PROMPT.search(text):
            # 先清除再发送，避免万一回包再次触发导致重复输入错误密码
            self._pending_ssh_password = None
            self._write_to_backend((pw + '\r').encode('utf-8'))

    def send_text(self, text: str):
        """发送文本到终端"""
        recovery = getattr(self, '_ssh_recovery', None)
        if recovery is not None and recovery.block_input:
            return
        if self.is_starting():
            if text == '\x03':
                self._startup_input.clear()
                self._retryable_quick_commands.clear()
            else:
                self._startup_input.append(lambda: self.send_text(text))
            return
        if self._backend is None or not getattr(self._backend, 'is_running', True):
            self._cancel_clipboard_probes()
            return
        if text == '\x03':
            self._cancel_clipboard_probes()
            self._reset_input_line()
            self._write_to_backend(b'\x03')
            return
        elif self._defer_native_paste_input(lambda: self.send_text(text)):
            return
        self._send_text_now(text)

    def _send_text_now(self, text: str) -> bool:
        """Write after deferred input has drained and report writer admission."""
        try:
            self._begin_input_line()
            submit = text.endswith(('\r', '\n'))
            candidate = None
            if submit:
                # A one-shot command has no echo yet. Its output is still recorded.
                command = text.rstrip('\r\n')
                if not command:
                    candidate = self._confirmed_input()
                elif not self._recording_input:
                    candidate = self.input_buffer + command
            if not self._write_to_backend(text.encode('utf-8')):
                self._cancel_clipboard_probes()
                return False
            if submit:
                self._reset_input_line()
                if candidate and candidate.strip():
                    self.input_recorded.emit(candidate)
            else:
                self._insert_input(text)
            return True
        except Exception as e:
            logger.warning(f"Send text error: {e}")
            return False

    def _paste_from_clipboard(self):
        """从剪贴板粘贴（支持文本、图片和音频文件）

        macOS 上 clipboard.mimeData() 在剪贴板含有 TIFF 图片数据时
        会在 Qt C++ 层面触发 segfault，Python 的 try/except 无法捕获。
        因此在 macOS 上完全避免调用 mimeData()，
        文本和图片/文件均通过后台原生读取。
        """
        recovery = getattr(self, "_ssh_recovery", None)
        if recovery is not None and recovery.block_input:
            return
        if self.is_starting():
            self._ensure_clipboard_watch()
            token = self._clipboard_change_token() if sys.platform == "darwin" else None
            generation = getattr(self, "_clipboard_generation", 0)
            if sys.platform == 'darwin':
                def read_startup_text():
                    if not self._clipboard_request_is_current(token, generation):
                        raise ValueError('Clipboard changed before startup paste')
                    value = _MacPasteboard.text()
                    if not self._clipboard_request_is_current(token, generation):
                        raise ValueError('Clipboard changed during startup paste')
                    return value

                snapshot = self._get_clipboard_executor().submit(read_startup_text)
            else:
                text = QApplication.clipboard().text()

            def paste_at_start():
                if self._clipboard_request_is_current(token, generation):
                    if sys.platform == 'darwin':
                        snapshot.cancel()
                    self._paste_from_clipboard()
                elif sys.platform == 'darwin':
                    self._queue_text_snapshot(snapshot, None)
                elif text:
                    self._paste_text_value(text)

            self._startup_input.append(paste_at_start)
            return
        if self._backend is None or not getattr(self._backend, 'is_running', True):
            return

        try:
            if sys.platform == 'darwin':
                self._paste_from_clipboard_macos(_MacPasteboard)
            else:
                # 其他平台：使用 Qt API（通常不会 segfault）
                self._paste_from_clipboard_qt(QApplication.clipboard())
        except Exception:
            logger.debug("_paste_from_clipboard: suppressed exception", exc_info=True)

    def _write_paste(self, data: bytes, *, require_bracketed: bool = False) -> bool:
        """将粘贴内容写入后端，必要时以 Bracketed Paste 序列包裹

        当应用（如 Claude Code）启用了 DECSET 2004 时，终端需要把粘贴内容
        包裹在 ESC[200~ ... ESC[201~ 之间，应用据此识别"整块粘贴"（而不是
        逐字键入），从而可以对粘贴的图片路径进行特殊处理（例如显示 [Image #N]）。

        括起来时还要去掉「末尾换行」：_prepare_paste_text 会把换行统一成 \\r，
        这在非 bracketed 的 shell 粘贴里是对的（每行当作一条命令回车执行），但在
        bracketed 模式下，末尾那个 \\r 会被夹进 ESC[200~…ESC[201~ 里，成为粘贴
        内容的一部分。像 Claude Code 登录时「Paste code here」这种单行输入框，会把
        末尾的 \\r 一并算进 code，导致校验失败（"Invalid code / 请确认复制了完整
        code"）。用户三击整行复制 OAuth code 时剪贴板常带尾随换行，正是此症。
        Windows Terminal(cmd) 在 bracketed 粘贴时也会剥掉尾随换行 —— 所以 cmd 正常、
        本终端却报错。这里只剥「末尾」的 \\r，行内换行照旧保留（多行粘进 TUI 编辑器
        仍然逐行生效）。
        """
        bracketed = self._is_bracketed_paste_enabled()
        if require_bracketed and not bracketed:
            return False
        self._begin_input_line()
        if bracketed:
            data = data.rstrip(b'\r\n')
            data = b'\x1b[200~' + data + b'\x1b[201~'
        accepted = self._write_to_backend(data)
        if not accepted:
            # 粘贴未进入后端时不能继续回放已排队的回车/后续字符。
            self._cancel_clipboard_probes()
        return accepted

    def _write_ordered_input(self, data):
        """鼠标等事件按操作顺序投递，不把控制序列记进命令历史。"""
        if self._defer_native_paste_input(lambda: self._write_ordered_input(data)):
            return True
        accepted = self._write_to_backend(data)
        if not accepted:
            self._cancel_clipboard_probes()
        return accepted

    def _is_bracketed_paste_enabled(self) -> bool:
        try:
            return bool(getattr(self.screen, '_bracketed_paste', False))
        except Exception:
            return False

    def _prepare_paste_text(self, text: str) -> bytes:
        """准备粘贴文本：将换行符转换为回车符（终端标准行为）

        在终端中，按下 Enter 键发送的是 \\r (CR)，而不是 \\n (LF)。
        粘贴多行文本时，需要将换行符转换为回车符，
        否则 PTY/ConPTY 可能无法正确处理行序，导致行倒序等问题。
        """
        # 先将 \r\n (Windows换行) 转为 \r，再将剩余 \n (Unix换行) 转为 \r
        text = text.replace('\r\n', '\r').replace('\n', '\r')
        return text.encode('utf-8')

    def _paste_from_clipboard_macos(self, clipboard, context=None):
        """macOS 粘贴处理 - 避免调用 mimeData() 防止 segfault

        重要顺序：先通过原生 JXA 检查图片/文件（public.file-url / public.tiff /
        public.png）。若剪贴板中存在图片或文件 URL，则由原生分支保存图片并插入
        生成的路径。只有当剪贴板里既没有图片也没有文件 URL 时，才回落到
        后台读取纯文本。

        原因：从 Finder 复制图片文件（或某些应用复制图片）时，剪贴板会同时包含
        file-url / 图片数据以及一份文本表示（文件路径字符串）。如果先读取文本，就会把那段文本路径原样粘入终端，从而绕过图片保存与
        正常的图片粘贴流程。
        """
        if context is None:
            context = _ClipboardPasteContext(self._clipboard_change_token(),
                                             getattr(self, '_clipboard_generation', 0))
            self._input_paste_context = context
        if self._defer_native_paste_input(
                lambda: self._paste_from_clipboard_macos(clipboard, context),
                context=context, clipboard_action=True):
            return
        if not self._clipboard_request_is_current(context.token, context):
            context.cancelled = True
            return
        # 先用原生 API 处理图片/文件。若处理成功（含图片/文件），直接返回。
        backend = self._backend

        def finished(handled):
            if not handled and not self._cleaned_up and self._backend is backend:
                self._queue_macos_text(clipboard, context)

        if self._paste_clipboard_data_macos_native(on_finished=finished, context=context):
            return

        self._queue_macos_text(clipboard, context)

    def _queue_macos_text(self, clipboard, context):
        context.captured = False
        future = self._get_clipboard_executor().submit(clipboard.text)
        self._queue_text_snapshot(future, context)

    def _queue_text_snapshot(self, future, context):
        def deliver():
            try:
                text = future.result()
            except Exception:
                logger.warning('Could not retrieve clipboard text')
                self._cancel_clipboard_probes()
                return
            if context is not None:
                context.captured = True
            if text:
                self._paste_text_value(text)

        token = context.token if context is not None else None
        self._insert_paste_request((future, None, token, self._backend, deliver, context))

        def ready(_future):
            try:
                self._clipboard_text_ready.emit()
            except RuntimeError:
                pass  # The terminal closed before the helper returned.

        future.add_done_callback(ready)

    def _paste_text_value(self, text):
        if self._defer_native_paste_input(lambda: self._paste_text_value(text)):
            return True
        if self._write_paste(self._prepare_paste_text(text)):
            self._insert_input(text)
            return True
        return False

    def insert_command_line(self, text: str) -> bool:
        """Paste editable text without sending a return or another control key."""
        if (not self.is_running() or not text
                or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in text)):
            return False
        return self._paste_text_value(text)

    # ---- 媒体路径投递：本地直接敲；SSH 标签先上传远端再敲远端路径 ----

    def _deliver_media_path(self, local_path: str, prefix: str = '', suffix: str = ''):
        """把一个图片/音视频文件的路径交给终端里的程序。

        本地 shell：直接敲本地路径。终端正跑着 ssh（归属窗口看进程判断）：本地路径
        对远端毫无意义——先让归属窗口把文件传到远端（走 Remote 面板已认证的
        连接），传完由 remote_upload_done 回到 GUI 线程敲远端路径；传不了
        （面板没连着这台机器）就退回敲本地路径，至少不吞掉这次粘贴。
        """
        if self._cleaned_up:
            return
        if (not getattr(self, '_native_paste_dispatching', False)
                and (getattr(self, '_native_paste_process', None) is not None
                     or getattr(self, '_native_paste_queue', None))):
            self._queue_terminal_action(lambda: self._deliver_media_path(local_path, prefix, suffix))
            self._start_next_clipboard_probe()
            return
        # 是否在 ssh 里由归属窗口看进程决定（手敲的 ssh、重启恢复的标签也算），
        # 不再只认标签打开时记的 _ssh_host_config
        owner = getattr(self, '_owner_window', None)
        uploader = getattr(owner, '_upload_pasted_media_for_terminal', None)
        if uploader is not None:
            self._ensure_paste_queue()
            request = _RemotePasteRequest(local_path, prefix, suffix, self._backend,
                                          getattr(self, '_native_paste_epoch', 0))
            self._pending_remote_pastes[request] = request
            self._insert_paste_request((request, None, None, self._backend,
                                        lambda: self._complete_remote_paste(request), None))
            try:
                if uploader(self, local_path, request=request):
                    return
            except Exception:
                logger.debug("_deliver_media_path: uploader failed", exc_info=True)
            self._on_remote_paste_finished(request, '')
            return
        self._type_media_path(local_path, prefix, suffix, local_path)

    def _type_media_path(self, path: str, prefix: str, suffix: str, local_path: str) -> bool:
        path_text = (prefix + path if prefix else self._quote_pasted_path(path)) + suffix
        if self._write_paste(path_text.encode('utf-8')):
            self._insert_input(path_text)
            self._remember_paste_image(local_path)
            self.image_pasted.emit(local_path)
            return True
        return False

    @staticmethod
    def _quote_pasted_path(path: str) -> str:
        """一个完整路径作为一个参数；Codex 的图片粘贴也支持 shell 引号。"""
        if sys.platform == 'win32':
            import subprocess
            return subprocess.list2cmdline([path])
        return shlex.quote(path)

    def _paste_file_paths(self, paths) -> bool:
        """文件 URL 粘贴与拖放共用，逐个投递而不回退成 Finder 的文件名文本。"""
        paths = [path for path in paths if isinstance(path, str) and path]
        for path in paths:
            self._queue_terminal_action(lambda path=path: self._paste_one_file_path(path))
        if paths:
            self._start_next_clipboard_probe()
        return bool(paths)

    def _paste_one_file_path(self, path):
        ext = Path(path).suffix.lower()
        if ext in self._AUDIO_EXTENSIONS or ext in self._VIDEO_EXTENSIONS or ext in self._IMAGE_EXTENSIONS:
            prefix = '@' if self.image_prefix_enabled else ''
            self._deliver_media_path(path, prefix=prefix, suffix=' ')
        else:
            text = self._quote_pasted_path(path) + ' '
            if self._write_paste(text.encode('utf-8')):
                self._insert_input(text)

    def _on_remote_upload_done(self, local_path: str, remote_path: str):
        """旧信号没有请求身份，不能用同名文件匹配新请求并向终端写入。"""
        logger.debug('Ignoring remote paste result without request identity')

    def _remote_paste_is_current(self, request):
        return (not self._cleaned_up and not request.cancelled
                and self._pending_remote_pastes.get(request) is request
                and self._backend is request.backend
                and request.epoch == getattr(self, '_native_paste_epoch', 0))

    def _on_remote_paste_finished(self, request, remote_path):
        if not self._remote_paste_is_current(request):
            self._pending_remote_pastes.pop(request, None)
            request.cancelled = True
            self._start_next_clipboard_probe()
            return
        if request.ready:
            return
        request.remote_path = remote_path
        request.future = None
        request.ready = True
        self._start_next_clipboard_probe()

    def _complete_remote_paste(self, request):
        if not self._remote_paste_is_current(request):
            return
        self._pending_remote_pastes.pop(request)
        self._type_media_path(request.remote_path or request.local_path,
                              request.prefix, request.suffix, request.local_path)

    def _image_save_dir(self) -> Path:
        """「Image to CWD」存图的目标目录（带兜底，绝不抛异常）。

        必须用终端 shell 的真实 cwd（get_cwd，lsof 取子进程目录），取不到
        再退启动时的工作目录、再退用户主目录。绝不能用 os.getcwd()——那是
        主进程的目录：打包 app 从 Finder 启动时是 `/`，mkdir `/.images` 因
        权限失败抛异常，曾把整个粘贴链路静默吞掉（v1.14 DMG 实测；源码
        运行时恰好从项目目录启动，两个 cwd 重合掩盖了此 bug）。
        目录创建失败逐级回退到临时目录——存图路径永远不该让粘贴失败。
        """
        return _image_directory(self._image_save_candidates())

    def _image_save_candidates(self):
        """GUI 只捕获目标目录；mkdir、复制及编码由保存线程执行。"""
        import tempfile
        candidates = []
        if self.image_save_local:
            cwd = None
            try:
                cwd = self.get_cwd()
            except Exception:
                logger.debug("_image_save_dir: suppressed exception", exc_info=True)
            cwd = cwd or getattr(self, '_working_dir', None) or str(Path.home())
            candidates.append(Path(cwd) / ".images")
        candidates.append(Path(tempfile.gettempdir()) / "smart_terminal_images")
        return candidates

    _clipboard_executor = None

    @classmethod
    def _get_clipboard_executor(cls):
        with cls._reflow_executor_lock:
            if cls._clipboard_executor is None:
                from concurrent.futures import ThreadPoolExecutor
                cls._clipboard_executor = ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix='clipboard')
            return cls._clipboard_executor

    def _remember_paste_image(self, path):
        if (not self._is_bracketed_paste_enabled()
                or Path(path).suffix.lower() not in self._IMAGE_EXTENSIONS):
            return
        # Delete + paste can be echoed as one frame with unchanged numbering.
        # Commit the pending removal before assigning the replacement its ID.
        entries = self._paste_thumbnails
        self._paste_edit = None
        entries[:] = [entry for entry in entries if not entry.deleting]
        if len(entries) < 16:
            entries.append(_PasteThumbnail(path))

    def _load_thumbnail(self, entry):
        from terminal_graphics import read_paste_thumbnail
        path, entry.path = entry.path, None
        try:
            future = self._get_clipboard_executor().submit(read_paste_thumbnail, path)
        except RuntimeError:
            return

        def ready(result):
            try:
                image = result.result()
                if image is not None:
                    self._thumbnail_ready.emit(entry, image)
            except (OSError, RuntimeError):
                pass

        future.add_done_callback(ready)

    def _accept_thumbnail(self, entry, image):
        if not self._cleaned_up and entry in self._paste_thumbnails:
            entry.image = image
            self.update()

    def _queue_image_save(self, source=None, image=None):
        request = _ImageSaveRequest(source, image, self._image_save_candidates(), self._backend,
                                    getattr(self, '_native_paste_epoch', 0))
        self._pending_image_saves[request] = request
        self._insert_paste_request((request, None, None, self._backend,
                                    lambda: self._complete_image_save(request), None))
        try:
            request.future = self._get_clipboard_executor().submit(_save_paste_image, request)
        except Exception:
            logger.exception('Could not queue clipboard image save')
            _remove_paste_file(source)
            self._on_image_save_finished(request, None)
            return

        def finished(future):
            request.future = None
            if future.cancelled():
                _remove_paste_file(source)
                path = None
            else:
                try:
                    path = future.result()
                except Exception:
                    logger.exception('Clipboard image worker failed')
                    path = None
            if request.cancelled:
                _remove_paste_file(path)
                return
            try:
                self._image_save_finished.emit(request, path)
            except RuntimeError:
                _remove_paste_file(path)

        request.future.add_done_callback(finished)
        self._start_next_clipboard_probe()

    def _image_save_is_current(self, request):
        return (not self._cleaned_up and not request.cancelled
                and self._pending_image_saves.get(request) is request
                and self._backend is request.backend
                and request.epoch == getattr(self, '_native_paste_epoch', 0))

    def _on_image_save_finished(self, request, path):
        request.image = None
        if not self._image_save_is_current(request):
            self._pending_image_saves.pop(request, None)
            request.cancelled = True
            if path:
                try:
                    self._get_clipboard_executor().submit(_remove_paste_file, path)
                except RuntimeError:
                    logger.warning('Image cleanup executor is already closed')
            self._start_next_clipboard_probe()
            return
        if not path:
            # 保存失败不能继续发送已排队的回车，避免执行不完整的输入。
            self._cancel_clipboard_probes()
            return
        request.path = path
        request.ready = True
        self._start_next_clipboard_probe()

    def _complete_image_save(self, request):
        if self._image_save_is_current(request):
            self._pending_image_saves.pop(request)
            self._deliver_media_path(request.path, prefix='', suffix='')

    # ---- macOS 剪贴板探测的跳过条件 ----

    def _clipboard_change_token(self):
        """macOS 剪贴板变更计数（NSPasteboard.changeCount）；拿不到返回 None。

        这是"剪贴板有没有变"的权威信号：截图到剪贴板（Cmd+Shift+Ctrl+4）不切换
        前台应用，而 Qt 只在应用重新激活时才比对 changeCount 发 dataChanged，
        单靠 dataChanged 会把新截图当成"没变"跳过探测、把图片粘贴静默吞掉。
        只是读一个整数，不碰 mimeData（那才是 TIFF segfault 的根源）。
        """
        try:
            from AppKit import NSPasteboard
            return int(NSPasteboard.generalPasteboard().changeCount())
        except Exception:
            return None

    def _on_clipboard_data_changed(self):
        """QClipboard.dataChanged：剪贴板变了，上次探测结果作废。"""
        self._clipboard_probe_stale = True
        self._clipboard_generation = getattr(self, '_clipboard_generation', 0) + 1

    def _ensure_clipboard_watch(self):
        if getattr(self, '_clipboard_watch_connected', False):
            return
        self._clipboard_watch_connected = True
        try:
            QApplication.clipboard().dataChanged.connect(self._on_clipboard_data_changed)
        except Exception:
            logger.debug("_ensure_clipboard_watch: connect failed", exc_info=True)

    def _paste_clipboard_data_macos_native(self, on_finished=None, context=None) -> bool:
        """macOS: 使用 osascript + JXA 原生 API 安全处理剪贴板图片/文件

        on_finished 非空时异步处理：True 表示已排队，实际是否处理了媒体
        经回调返回；False 表示可立即回落到文本。无回调时提供同步结果。

        两处省开销：
        · 剪贴板自上次探测起没变（dataChanged 没响 且 changeCount 相同）且上次
          结果是"无图片/文件"→ 跳过 40~60ms 的同步 osascript，直接回落文本粘贴。
        · 图片先由 JXA 写到系统临时文件，确认真是图片后才创建 .images 目录并
          移过去；以前每次 Cmd+V（含纯文本）都先在 cwd 下 mkdir .images。
        """
        import subprocess
        import tempfile
        from datetime import datetime

        self._ensure_clipboard_watch()
        token = context.token if context is not None else self._clipboard_change_token()
        if (token is not None
                and not getattr(self, '_clipboard_probe_stale', True)
                and getattr(self, '_clipboard_probe_none', False)
                and token == getattr(self, '_clipboard_probe_token', None)):
            return False

        try:
            fd, tmp_path = tempfile.mkstemp(prefix='stellar_paste_', suffix='.png')
            os.close(fd)
        except OSError:
            # 临时目录都不可写：退回直接写目标目录（极端兜底）
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            tmp_path = str(self._image_save_dir() / f"paste_{timestamp}.png")

        escaped_path = tmp_path.replace('\\', '\\\\').replace('"', '\\"')

        # JXA (JavaScript for Automation) 脚本
        # 通过 NSPasteboard 原生 API 安全读取剪贴板，在子进程中运行
        # 即使出错也不会导致主进程崩溃
        jxa_script = f'''
ObjC.import('AppKit');
var pb = $.NSPasteboard.generalPasteboard;
var types = pb.types;
var hasTIFF = types && types.containsObject('public.tiff');
var hasPNG = types && types.containsObject('public.png');
var paths = [];
function addFileURL(value) {{
    if (!value) return;
    var url = $.NSURL.URLWithString(value);
    if (url && url.isFileURL) {{
        var path = ObjC.unwrap(url.path);
        if (path && paths.indexOf(path) < 0) paths.push(path);
    }}
}}
// 不把 JS 类数组传给 readObjectsForClassesOptions：JXA 会将其中的类
// 桥接成 NSDictionary，NSPasteboard 因而拒绝读取并返回空结果。
var items = pb.pasteboardItems;
if (items) {{
    for (var i = 0; i < items.count; i++) {{
        addFileURL(items.objectAtIndex(i).stringForType('public.file-url'));
    }}
}}
if (paths.length === 0) addFileURL(pb.stringForType('public.file-url'));
var legacy = pb.propertyListForType('NSFilenamesPboardType');
if (legacy) {{
    var files = ObjC.deepUnwrap(legacy);
    if (Array.isArray(files)) {{
        for (var j = 0; j < files.length; j++) {{
            if (typeof files[j] === 'string' && files[j]
                && paths.indexOf(files[j]) < 0) paths.push(files[j]);
        }}
    }}
}}
if (paths.length > 0) {{
    "FILES_JSON:" + JSON.stringify(paths);
}} else if (hasTIFF || hasPNG) {{
    var imgData = hasPNG ? pb.dataForType('public.png') : pb.dataForType('public.tiff');
    if (imgData && imgData.length > 0) {{
        var rep = $.NSBitmapImageRep.imageRepWithData(imgData);
        if (rep) {{
            var pngData = rep.representationUsingTypeProperties(4, $({{}}));
            if (pngData && pngData.length > 0) {{
                if (pngData.writeToFileAtomically("{escaped_path}", true)) {{
                    "IMAGE_OK";
                }} else {{ "NOTHING"; }}
            }} else {{ "NOTHING"; }}
        }} else {{ "NOTHING"; }}
    }} else {{ "NOTHING"; }}
}} else {{ "NOTHING"; }}
'''

        # 探测期间剪贴板若又变了，dataChanged 会把 stale 重新置 True
        self._clipboard_probe_stale = False
        self._clipboard_probe_token = token
        self._clipboard_probe_none = False
        if on_finished is not None:
            self._queue_clipboard_probe(jxa_script, tmp_path, token, on_finished, context)
            return True
        try:
            result = subprocess.run(
                ['osascript', '-l', 'JavaScript', '-e', jxa_script],
                capture_output=True, text=True, timeout=10
            )
            output = result.stdout.strip()
        except Exception:
            output = ''
        return self._finish_clipboard_probe(output, tmp_path)

    def _ensure_paste_queue(self):
        from collections import deque
        if not hasattr(self, '_native_paste_queue'):
            self._native_paste_queue = deque()
            self._native_paste_process = None

    def _insert_paste_request(self, request):
        self._ensure_paste_queue()
        if getattr(self, '_native_paste_dispatching', False):
            position = getattr(self, '_native_paste_insertions', 0)
            self._native_paste_queue.insert(position, request)
            self._native_paste_insertions = position + 1
        else:
            self._native_paste_queue.append(request)

    def _queue_terminal_action(self, callback):
        # 路径等数据已经捕获，不需要再次依赖剪贴板内容，只检查终端会话。
        self._insert_paste_request((None, None, None, self._backend, callback, None))

    def _queue_clipboard_probe(self, script, path, token, callback, context=None):
        generation = context if context is not None else getattr(self, '_clipboard_generation', 0)
        request = (script, path, token, self._backend, callback, generation)
        self._insert_paste_request(request)
        if self._native_paste_process is None:
            self._start_next_clipboard_probe()

    def _defer_native_paste_input(self, callback, *, context=None, clipboard_action=False):
        """按用户操作顺序排队；设备查询应答仍走 _write_to_backend 立即发送。"""
        if getattr(self, '_native_paste_dispatching', False):
            return False
        queue = getattr(self, '_native_paste_queue', None)
        if getattr(self, '_native_paste_process', None) is None and not queue:
            return False
        if context is None:
            context = getattr(self, '_input_paste_context', None)
            if context is not None and context.cancelled:
                context = None
        token = context.token if context is not None else None
        kind = _CLIPBOARD_PASTE_ACTION if clipboard_action else None
        queue.append((kind, None, token, self._backend, callback, context))
        return True

    def _clipboard_request_is_current(self, token, generation):
        if isinstance(generation, _ClipboardPasteContext):
            if generation.cancelled:
                return False
            if generation.captured:
                return True
            generation = generation.generation
        if generation is not None and generation != getattr(self, '_clipboard_generation', 0):
            return False
        if token is None:
            return True
        current = self._clipboard_change_token()
        return current is None or token == current

    def _defer_terminal_key(self, event):
        recovery = getattr(self, '_ssh_recovery', None)
        if recovery is not None and recovery.block_input:
            event.accept()
            return True
        if self.is_starting():
            copied = event.clone()
            self._startup_input.append(lambda: self.keyPressEvent(copied))
            event.accept()
            return True
        if (getattr(self, '_native_paste_dispatching', False)
                or (getattr(self, '_native_paste_process', None) is None
                    and not getattr(self, '_native_paste_queue', None))):
            return False
        copied = QKeyEvent(event.type(), event.key(), event.modifiers(), event.text(),
                           event.isAutoRepeat(), event.count())
        if self._defer_native_paste_input(lambda: self.keyPressEvent(copied)):
            event.accept()
            return True
        return False

    @staticmethod
    def _remove_clipboard_temp(path):
        if path is None:
            return
        try:
            os.unlink(path)
        except OSError:
            pass

    def _start_next_clipboard_probe(self):
        if (self._cleaned_up or getattr(self, '_paste_drain_scheduled', False)
                or getattr(self, '_native_paste_draining', False)
                or getattr(self, '_native_paste_dispatching', False)):
            return
        self._native_paste_draining = True
        try:
            self._drain_clipboard_probes()
        finally:
            self._native_paste_draining = False

    def _continue_paste_drain(self):
        self._paste_drain_scheduled = False
        self._start_next_clipboard_probe()

    def _drain_clipboard_probes(self):
        """一次只启动一个异步脚本，保持连续 Cmd+V 的投递顺序。"""
        queue = self._native_paste_queue
        started = time.monotonic()
        processed = 0
        while queue and self._native_paste_process is None:
            if processed and (processed >= self._PASTE_DRAIN_MAX_ACTIONS
                              or time.monotonic() - started >= self._PASTE_DRAIN_BUDGET_S):
                # 上传完成后可能积压大量按键/API 输入，分批回放，留出 GUI 事件时间。
                from PyQt6.QtCore import QTimer
                self._paste_drain_scheduled = True
                QTimer.singleShot(0, self._continue_paste_drain)
                return
            processed += 1
            script, path, token, backend, callback, generation = queue[0]
            valid = (not self._cleaned_up and self._backend is backend
                     and self._clipboard_request_is_current(token, generation))
            if isinstance(script, Future):
                if valid and not script.done():
                    return
                if valid:
                    script = None
                else:
                    script.cancel()
                    if isinstance(generation, _ClipboardPasteContext):
                        generation.cancelled = True
                    queue.popleft()
                    continue
            if isinstance(script, (_RemotePasteRequest, _ImageSaveRequest)):
                is_image = isinstance(script, _ImageSaveRequest)
                current = (self._image_save_is_current(script) if is_image
                           else self._remote_paste_is_current(script))
                if valid and current and not script.ready:
                    return
                if valid and current:
                    script = None
                else:
                    queue.popleft()
                    pending = self._pending_image_saves if is_image else self._pending_remote_pastes
                    pending.pop(script, None)
                    script.cancelled = True
                    if script.future is not None:
                        future, script.future = script.future, None
                        future.cancel()
                    continue
            if script is None or script is _CLIPBOARD_PASTE_ACTION:
                queue.popleft()
                if valid:
                    self._native_paste_dispatching = True
                    self._native_paste_insertions = 0
                    try:
                        callback()
                    except Exception:
                        logger.exception('Deferred terminal input failed')
                    finally:
                        self._native_paste_dispatching = False
                        self._native_paste_insertions = 0
                elif script is _CLIPBOARD_PASTE_ACTION and isinstance(generation, _ClipboardPasteContext):
                    generation.cancelled = True
                continue
            if not valid:
                if isinstance(generation, _ClipboardPasteContext):
                    generation.cancelled = True
                queue.popleft()
                self._remove_clipboard_temp(path)
                continue
            self._launch_clipboard_probe(queue[0])
            if self._native_paste_process is not None:
                return
            # FailedToStart 也可能在 start() 内同步触发；继续处理剩余输入。

    def _launch_clipboard_probe(self, request):
        # 每个进程有独立的闭包，避免同步启动失败后旧回调引用下一次循环的变量。
        from PyQt6.QtCore import QProcess, QTimer
        script, path, token, backend, callback, generation = request
        queue = self._native_paste_queue
        process = QProcess(self)
        self._native_paste_process = process
        timer = QTimer(process)
        timer.setSingleShot(True)
        timer.timeout.connect(process.kill)
        completed = False
        epoch = getattr(self, '_native_paste_epoch', 0)

        def finish(*args):
            nonlocal completed
            if completed:
                return
            completed = True
            timer.stop()
            output = bytes(process.readAllStandardOutput()).decode('utf-8', 'replace').strip()
            valid = (not self._cleaned_up and self._backend is backend
                     and epoch == getattr(self, '_native_paste_epoch', 0)
                     and self._clipboard_request_is_current(token, generation))
            if isinstance(generation, _ClipboardPasteContext):
                generation.captured = valid
                generation.cancelled = not valid
            if queue and queue[0][1] == path:
                queue.popleft()
            try:
                if valid:
                    self._native_paste_dispatching = True
                    self._native_paste_insertions = 0
                    callback(self._finish_clipboard_probe(output, path, defer_image=True))
                else:
                    self._remove_clipboard_temp(path)
            except Exception:
                logger.exception('Clipboard paste completion failed')
            finally:
                self._native_paste_dispatching = False
                self._native_paste_insertions = 0
                self._native_paste_process = None
                process.deleteLater()
                self._start_next_clipboard_probe()

        process.finished.connect(finish)
        process.errorOccurred.connect(
            lambda error: finish() if error == QProcess.ProcessError.FailedToStart else None)
        timer.start(10_000)
        process.start('osascript', ['-l', 'JavaScript', '-e', script])

    def _cancel_clipboard_probes(self):
        self._native_paste_epoch = getattr(self, '_native_paste_epoch', 0) + 1
        context = getattr(self, '_input_paste_context', None)
        if context is not None:
            context.cancelled = True
        self._input_paste_context = None
        requests = list(self._pending_remote_pastes) + list(self._pending_image_saves)
        self._pending_remote_pastes.clear()
        self._pending_image_saves.clear()
        for request in requests:
            request.cancelled = True
            if request.future is not None:
                future, request.future = request.future, None
                future.cancel()
        process = getattr(self, '_native_paste_process', None)
        if process is not None:
            process.kill()
        queue = getattr(self, '_native_paste_queue', ())
        for queued, path, _, _, _, _ in queue:
            if isinstance(queued, Future):
                queued.cancel()
            self._remove_clipboard_temp(path)
        if queue:
            queue.clear()

    def _finish_clipboard_probe(self, output, tmp_path, *, defer_image=False):
        import shutil
        from datetime import datetime

        try:
            if output == "IMAGE_OK" and os.path.isfile(tmp_path):
                if defer_image:
                    self._queue_image_save(source=tmp_path)
                    tmp_path = None  # 文件的所有权已转交保存线程
                    return True
                # 确认是图片了，才解析/创建存图目录并把临时文件移过去
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                save_path = str(self._image_save_dir() / f"paste_{timestamp}.png")
                try:
                    shutil.move(tmp_path, save_path)
                except OSError:
                    logger.debug("image paste: move to save dir failed", exc_info=True)
                    save_path = tmp_path   # 移不动就用临时文件本身，粘贴不该失败
                    tmp_path = None        # 别让 finally 把它删了
                # 粘贴图片时发送正确转义的路径（不加 @ 前缀、不加尾部空格）。
                # 若应用（如 Claude Code）启用了 Bracketed Paste，_write_paste
                # 会将内容包裹在 ESC[200~/ESC[201~ 之间，应用据此识别为整块粘贴
                # 并把路径显示为 [Image #N]；未启用时则直接落为原始路径文本。
                # SSH 标签：先上传到远端，传完再敲远端路径（见 _deliver_media_path）
                self._deliver_media_path(save_path, prefix='', suffix='')
                return True

            elif output.startswith("FILES_JSON:"):
                paths = json.loads(output[len("FILES_JSON:"):])
                if isinstance(paths, list):
                    return self._paste_file_paths(paths)

            # output == "NOTHING" 或其他非预期输出：剪贴板无图片/文件
            # 只有明确的 NOTHING 才允许下次跳过探测（osascript 出错要重探）
            self._clipboard_probe_none = (output == "NOTHING")
            return False
        except Exception:
            # osascript 失败时，保守地返回 False，让调用方尝试文本粘贴
            return False
        finally:
            # 没用上的临时文件（纯文本/文件 URL/出错）清掉
            try:
                if tmp_path and os.path.isfile(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass

    def _paste_from_clipboard_qt(self, clipboard):
        """非 macOS 平台：使用 Qt API 处理剪贴板粘贴"""
        mime_data = clipboard.mimeData()
        if mime_data is None:
            return

        # 检查是否有文件URL（可能是音频、视频、图片等文件）
        if mime_data.hasUrls():
            paths = [url.toLocalFile() for url in mime_data.urls() if url.isLocalFile()]
            if self._paste_file_paths(paths):
                return

        # 检查是否有图片
        if mime_data.hasImage():
            try:
                image = clipboard.image()
            except Exception:
                image = None
            if image is not None and not image.isNull():
                from PyQt6.QtGui import QImage
                self._queue_image_save(image=QImage(image))
                return

        # 处理文本粘贴
        text = clipboard.text()
        if not text:
            return

        self._paste_text_value(text)
