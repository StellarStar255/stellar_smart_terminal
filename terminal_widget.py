"""
嵌入式终端控件
基于PyQt6 + pyte实现的完整终端模拟器
支持 Windows (pywinpty) 和 Unix (pty) 平台
"""
import os
import re
import sys
import time
import shutil
import codecs
import itertools
import threading
from contextlib import contextmanager
from collections import OrderedDict, deque
from terminal_sequences import TerminalSequenceBuffer
from terminal_turn import local_input
from typing import Optional, List
from pathlib import Path
import unicodedata

import pyte
from pyte.screens import wcwidth

# screen 层已拆到 terminal_screen（此处再导出，保持既有 import 路径可用）
from terminal_screen import (
    CompatibleHistoryScreen, INTERACTION_MARKERS,
    reflow_rows, map_reflow_position,  # noqa: F401 —— 再导出：测试与旧代码从这里导入
)

from terminal_render import TerminalRenderMixin
from terminal_scroll import TerminalScrollSearchMixin
from terminal_mouse import TerminalMouseMixin
from terminal_input import TerminalInputMixin
from terminal_backend import create_widget_backend as create_backend, TerminalBackend
from i18n import t
from app_logging import get_logger
from utils import get_data_dir

logger = get_logger(__name__)

# --- 取进程 cwd 的原生实现（不 fork） ---
# 旧实现只有 `lsof -a -d cwd -p <pid>`：每次约 27ms，且在 GUI 线程同步调用
# （切标签页/分屏/粘贴图片都会触发）。更糟的是 cwd 落在挂死的网络挂载点上时
# lsof 会一路顶到 2s 超时——多标签场景下表现为「别的终端也跟着卡住」。
# 原生接口约 0.2ms 且不会阻塞：Linux 读 /proc，macOS 走 libproc。
# lsof 仅作为两者都失败时的后台兜底，GUI 不等待它。
_PROC_PIDVNODEPATHINFO = 9      # <sys/proc_info.h>
_VNODE_PATH_OFFSET = 152        # offsetof(struct vnode_info_path, vip_path)
_PROC_VNODEPATHINFO_SIZE = 2352  # sizeof(struct proc_vnodepathinfo)
_libproc = None                 # 懒加载；None=未尝试，False=不可用


def _cwd_via_native(pid: int) -> Optional[str]:
    """取指定进程的当前工作目录，不创建子进程。失败返回 None。"""
    if sys.platform.startswith('linux'):
        try:
            return os.readlink(f'/proc/{pid}/cwd')
        except OSError:
            return None
    if sys.platform != 'darwin':
        return None
    global _libproc
    if _libproc is None:
        try:
            import ctypes
            import ctypes.util
            _libproc = ctypes.CDLL(ctypes.util.find_library('c'), use_errno=True)
        except Exception:
            logger.debug("libproc unavailable", exc_info=True)
            _libproc = False
    if not _libproc:
        return None
    try:
        import ctypes
        buf = ctypes.create_string_buffer(_PROC_VNODEPATHINFO_SIZE)
        n = _libproc.proc_pidinfo(pid, _PROC_PIDVNODEPATHINFO,
                                  ctypes.c_uint64(0), buf,
                                  _PROC_VNODEPATHINFO_SIZE)
        if n != _PROC_VNODEPATHINFO_SIZE:
            return None
        raw = buf.raw[_VNODE_PATH_OFFSET:]
        path = raw.split(b'\0', 1)[0].decode('utf-8', 'replace')
        return path or None
    except Exception:
        logger.debug("proc_pidinfo failed", exc_info=True)
        return None


def _cwd_via_lsof(pid: int) -> Optional[str]:
    """仅在线程池运行；不 stat 目录，避免网络挂载点拖住调用线程。"""
    import subprocess
    try:
        result = subprocess.run(
            ['lsof', '-a', '-d', 'cwd', '-p', str(pid), '-Fn'],
            capture_output=True, text=True, timeout=2)
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if line.startswith('n/'):
                    return line[1:]
    except Exception:
        logger.debug("cwd fallback failed", exc_info=True)
    return None


# 复制拼接时用于识别「新的结构行」（列表项/有序列表/标题/引用）。
# 这类行即使上一行被填满，也不应被并入上一行，必须保留换行。
_LIST_MARKER_RE = re.compile(r'^(?:[-*+•‣◦·]|\d{1,3}[.)]|[A-Za-z][.)]|#{1,6}|>)\s')

# 强 token 分隔符：URL/路径/命令/参数里常见，散文里几乎不出现。断点处的串含这些
# 字符即可判定为「被行宽截断的长 token」而非散文折行（'.'、'-' 二者皆有歧义，故
# 不收入此集合，改由「整段长度放不下一行」这一信号兜底）。
_TOKEN_SEP_RE = re.compile(r'[/:@=?&%#~\\]')


def _need_boundary_space(last_char: str, first_char: str) -> bool:
    """判断应用层软换行拼接时是否需要在边界处插入空格"""
    if not last_char or not first_char:
        return False
    # 边界已经有空白（前一行尾部空格或后一行首部空格），不再额外补空格
    if last_char.isspace() or first_char.isspace():
        return False
    last_wide = unicodedata.east_asian_width(last_char) in ('F', 'W')
    first_wide = unicodedata.east_asian_width(first_char) in ('F', 'W')
    if last_wide and first_wide:
        return False  # CJK + CJK: 不需要空格
    # Latin+CJK, CJK+Latin, Latin+Latin: 需要空格（词边界）
    return True


def merge_extracted_lines(rows, columns: int,
                          strip_soft_trailing: bool = False) -> str:
    """把从终端缓冲区提取的逐行内容合并成复制用文本（纯函数，无 Qt 依赖）。

    rows: [(text, is_soft, last_content_col, spaceless, can_heuristic), ...]
        text             —— 该行（或选区内）的文本；软换行行保留尾部空格
        is_soft          —— 终端层软换行（DECAWM 自动换行）标记
        last_content_col —— 整行最后一个非空格字符的列结尾位置（-1 表示空行）
        spaceless        —— 整行内容无内部空格（单一连续 token，如 URL/路径/哈希）
        can_heuristic    —— 是否允许应用层折行启发式（选区未覆盖整行宽度时为 False）
    columns: 终端实际列宽
    strip_soft_trailing: 拼接前去掉软换行行的尾部空格。Windows ConPTY 重绘
        时会把行尾清空区写成真实空格、且不发换行地连续绘制——pyte 在右缘
        自动折行，把应用层折行的行误标成「终端软换行」，行尾填充空格随
        无缝拼接混进结果（复制跨行 URL 平白多出几个空格）。ConPTY 之下
        软换行行的尾部空格不可信，一律剥掉。Unix pty 不开启：真实软换行
        行的尾部空格是内容（字符串内多个空格恰跨折行处），必须保留。

    换行类型（look-ahead 决定）：
        0=硬换行（保留换行）；1=终端软换行（无缝拼接）；
        2=应用层「散文」折行（按词边界折 → 拼接时补回词间空格）；
        3=应用层「token 截断」折行（长 token 被强行从中间截断，如 URL/路径/哈希 →
          必须无缝直接拼接，绝不能补空格，否则会把 URL 拦腰插入空格导致登录失效）
    """
    rows = list(rows)
    n = len(rows)
    if n == 0:
        return ""

    if strip_soft_trailing:
        rows = [(t.rstrip(), s, lc, sp, ch) if s else (t, s, lc, sp, ch)
                for (t, s, lc, sp, ch) in rows]

    # 估算每行所在「连续非软换行行块」的应用层折行宽度（块内最大内容列）。
    # 这样即使应用（如 Claude Code 的盒子边距）按比终端更窄的宽度折行，也能正确识别
    # 散文折行点，而不是依赖「填满到终端右边缘」这个会被边距破坏的假设。
    run_max = [r[2] for r in rows]
    i = 0
    while i < n:
        if rows[i][1]:  # 软换行行不参与应用层折行块
            i += 1
            continue
        j = i
        while j < n and not rows[j][1]:
            j += 1
        block_max = max((rows[k][2] for k in range(i, j)), default=-1)
        for k in range(i, j):
            run_max[k] = block_max
        i = j

    # 判断每行是「被宽度折断的续行」（拼接）还是「故意的新行」（保留换行）：
    #  · 无内部空格的长 token（URL/路径/哈希）：只有写满（或因行尾放不下宽字符而差
    #    1 列写满）终端实际宽度才视为被截断 —— 用 columns 而非块内 run_max 判断，
    #    否则块内最长的那行恒满足「last_col >= run_max - 2」，会把 ls -1 输出的
    #    多条长短不一的独立路径误并成一行。
    #  · 散文：用经典 unwrap 判据——下一行第一个词在本行放不下 → 是被折断的续行
    #    （折行宽度用本块实测的 run_max，兼容应用按盒子边距比终端更窄折行的情况）。
    #  · 列表项/标题等结构行（_LIST_MARKER_RE）即使上一行填满也强制保留换行。
    threshold_low = max(8, int(columns * 0.40))
    resolved = []
    for i, (text, is_soft, last_col, spaceless, can_h) in enumerate(rows):
        if i == n - 1:
            resolved.append((text, 0))
            continue
        if is_soft:
            resolved.append((text, 1))
            continue
        wrap_type = 0
        nxt = rows[i + 1][0] if can_h else ''
        next_core = nxt.strip()
        if (can_h and last_col >= 0 and next_core
                and run_max[i] >= threshold_low
                and not _LIST_MARKER_RE.match(next_core)):
            # 折行宽度参照：整行单 token（spaceless，如 ls -1 的独立路径）必须真的写满
            # 终端右边缘(columns)才算被宽度截断，避免把多条独立路径误并；带前缀的行
            # （如 "cd <path>"、"docker push <url>"）用本块实测折行宽 run_max —— 兼容
            # 应用按比终端更窄的盒子边距折行，以及「Claude Code 折完行后终端又被拉宽
            # （弹簧展宽等）」导致行尾早于终端右缘的常见情形。
            wrap_edge = columns if spaceless else run_max[i]
            filled_to_edge = last_col >= wrap_edge - 2
            # 断点两侧各自的连续非空白串（拼起来即被截断的 token 候选）
            tail = text[text.rfind(' ') + 1:] if text else ''      # 本行末尾连续非空白
            head = next_core.split(None, 1)[0] if next_core else ''  # 下一行开头连续非空白
            # 用显示列宽（CJK 全角占 2 列）与 wrap_edge/threshold_low 比较，
            # 否则 20 个全角字符顶满 40 列的行会因 len==20 够不着门槛而漏判。
            combined = sum(max(wcwidth(ch), 0) for ch in tail + head)
            has_sep = bool(_TOKEN_SEP_RE.search(tail) or _TOKEN_SEP_RE.search(head))
            # 续行是否带前导缩进：Claude Code 等把列表项 "- <url>" 折行时，续行会缩进
            # 对齐到列表内容起点（悬挂缩进），此时 nxt[0] 是空格。
            next_indented = bool(nxt) and nxt[0].isspace()
            # 断点是否把一个连续 token 从中间截断：填满到折行宽、本行结尾非空白，且拼起来
            # 确是「一个较长的 token」——含强分隔符(URL/路径/命令)且够长(≥threshold_low)，
            # 或长到铺满整行宽(即便无分隔符也必是被宽度截断)。满足则无缝拼接、绝不补空格/
            # 换行。修复 "docker push <长URL>" / "cd <长路径>" / 列表项 "- 下载源:<长URL>"
            # 折行(续行带悬挂缩进)这类被误当散文折行而插入空格的老问题。
            # 关键：带悬挂缩进的续行只有在断点确含强分隔符(URL/路径)时才认定为 token 续行
            # ——否则(缩进的散文续行、无分隔符)照旧按散文处理，避免把缩进散文误粘成一坨。
            boundary_mid_token = (
                filled_to_edge
                and text[-1:] and not text[-1].isspace()
                and (not next_indented or has_sep)
                and ((has_sep and combined >= threshold_low)
                     or combined >= wrap_edge)
            )
            if boundary_mid_token:
                wrap_type = 3
            elif not spaceless:
                # 散文按词边界折行：下一行首词在本行放不下（本行未填满到边缘，留有
                # 空位）→ 是被折断的续行，拼接时按需补回一个词间空格。
                first_word = next_core.split(None, 1)[0]
                gap = run_max[i] - last_col  # 本行尾部到折行宽度的剩余列数
                if gap <= len(first_word) + 1:
                    wrap_type = 2
        resolved.append((text, wrap_type))

    # 组合结果
    result = []
    for i, (text, wrap_type) in enumerate(resolved):
        if i > 0:
            prev_wrap = resolved[i - 1][1]
            if prev_wrap == 1:
                pass  # 终端软换行：无缝拼接，保留原字符（含真实的前导空格）
            elif prev_wrap == 3:
                # 应用层 token 截断折行：续行可能带对齐悬挂缩进（列表项 "- <url>" 折行
                # 对齐），去掉后无缝拼接，绝不补空格——否则 URL 里会凭空多出一个空格。
                text = text.lstrip()
            elif prev_wrap == 2:
                # 散文续行：把对齐缩进折叠掉，必要时补回一个词间空格
                text = text.lstrip()
                if result and text:
                    last_ch = result[-1][-1] if result[-1] else ''
                    first_ch = text[0]
                    if last_ch and first_ch and _need_boundary_space(last_ch, first_ch):
                        result.append(' ')
            else:
                result.append('\n')
        result.append(text)

    # 去除整体结果的尾部空白：软换行行会保留尾部空格（它们是续行的真实内容），
    # 但整段末尾的空白没有任何意义，且会污染剪贴板（例如复制登录 URL / 授权码时
    # 末尾多出一个空格导致粘贴失效）。
    return ''.join(result).rstrip()


# ==================== 终端 resize reflow（重排）====================
#
# pyte 0.8 原生 resize 在列数变小时对每行 line.pop(x) 永久删除超宽内容，
# 拉宽后内容丢失；行数变化时只在底部加空行/从顶部删行，不与历史交互。
# 下面的纯函数（无 Qt/pyte Screen 依赖，便于直接单测）实现 iTerm2 式 reflow：
# 把屏幕+历史中的软换行物理行拼回逻辑行，按新宽度重新折行。

from PyQt6.QtWidgets import (
    QWidget, QApplication, QHBoxLayout, QPushButton, QLabel, QFileDialog, QSizePolicy, QScrollBar
)
from PyQt6.QtCore import QSocketNotifier, QThread, pyqtSignal, Qt, QTimer, QUrl, QPoint
from PyQt6.QtGui import (
    QFont, QColor, QPainter, QPen, QFontMetrics, QFontMetricsF, QFontInfo,
    QResizeEvent, QDesktopServices, QPixmap
)


class _MarkScrollBar(QScrollBar):
    """终端右缘滚动条 + 命令标记刻度。

    marks_fraction_provider 返回 0..1 的比例列表（命令输入行在全部内容中的
    位置），在槽轨道上画细刻度线，配合 Alt+↑/↓ 的命令间跳转做视觉锚点。
    """

    def __init__(self, orientation, parent=None):
        super().__init__(orientation, parent)
        self.marks_fraction_provider = None

    def paintEvent(self, event):
        super().paintEvent(event)
        provider = self.marks_fraction_provider
        if provider is None:
            return
        try:
            fractions = provider()
        except Exception:
            logger.debug("paintEvent: mark provider failed", exc_info=True)
            return
        if not fractions:
            return
        painter = QPainter(self)
        color = QColor(120, 180, 255, 170)
        h = self.height()
        w = self.width()
        for f in fractions:
            y = 1 + int(f * (h - 3))
            painter.fillRect(2, y, w - 4, 2, color)
        painter.end()


class TerminalSignalBridge(QThread):
    """信号桥：将后端回调转换为 Qt 信号（线程安全）"""
    output_received = pyqtSignal(bytes)
    host_frame = pyqtSignal(object, object)
    process_finished = pyqtSignal(int)


class _PaneHandleBar(QWidget):
    """窗格顶部那条把手：按住拖过阈值 → 让主窗口开始挪窗格；双击 → 放大或还原。"""

    DRAG_THRESHOLD = 6

    def __init__(self, terminal):
        super().__init__(terminal)
        self._terminal = terminal
        self._press_pos = None

    # 鼠标事件一律在这里吃掉、不往父级（终端）传：QWidget 默认 ignore 会让
    # 按下/拖动落到终端的鼠标处理里 → 拖把手时整屏文字被"选中"成一片蓝。

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        event.accept()

    def mouseMoveEvent(self, event):
        if self._press_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            if (event.pos() - self._press_pos).manhattanLength() > self.DRAG_THRESHOLD:
                self._press_pos = None
                self.setCursor(Qt.CursorShape.OpenHandCursor)
                self._terminal.pane_drag_requested.emit(self.mapToGlobal(event.pos()))
        event.accept()

    def mouseReleaseEvent(self, event):
        self._press_pos = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = None
            import drag_feedback
            owner = getattr(self._terminal, '_owner_window', None)
            if owner is not None:
                drag_feedback.toggle_zoom(owner, self._terminal)
            else:
                self._terminal.rename_split_requested.emit()
        event.accept()

    def contextMenuEvent(self, event):
        self._terminal.pane_menu_requested.emit(event.globalPos())
        event.accept()


class TerminalWidget(TerminalInputMixin, TerminalMouseMixin,
                     TerminalScrollSearchMixin, TerminalRenderMixin, QWidget):
    """
    完整终端模拟器控件
    使用pyte进行终端转义序列处理
    """

    # 判断应用层软换行拼接时是否需要在边界处插入空格
    # （实现在模块级，供 merge_extracted_lines 纯函数共用；保留静态方法别名，
    #  test_terminal_text_extract 经 widget 属性直测）
    _need_boundary_space = staticmethod(_need_boundary_space)

    # 信号
    input_recorded = pyqtSignal(str)
    output_recorded = pyqtSignal(str)
    process_start_changed = pyqtSignal()
    session_ended = pyqtSignal()
    image_pasted = pyqtSignal(str)  # 图片粘贴信号，参数为图片路径
    file_link_requested = pyqtSignal(str, int)
    # SSH 标签里粘贴的图片先上传到远端，传完再把远端路径敲进终端：
    # (本地路径, 远端路径；失败为空串)。工作线程发出，槽在 GUI 线程跑
    remote_upload_done = pyqtSignal(str, str)
    _remote_paste_finished = pyqtSignal(object, str)
    _image_save_finished = pyqtSignal(object, object)
    _thumbnail_ready = pyqtSignal(object, object)
    _clipboard_text_ready = pyqtSignal()
    raw_output_received = pyqtSignal(str)  # 原始输出信号（用于 OpenAI API 服务器）
    close_tab_requested = pyqtSignal()  # 请求关闭当前标签页 (Cmd+W)
    new_tab_requested = pyqtSignal()  # 请求新建标签页 (Cmd+T)
    new_terminal_requested = pyqtSignal()  # 请求新建并启动终端 (Cmd+N)
    manage_presets_requested = pyqtSignal()  # 请求打开预设管理对话框
    add_command_requested = pyqtSignal()  # 请求添加新命令
    manage_local_presets_requested = pyqtSignal()  # 请求打开本地预设管理对话框
    add_local_command_requested = pyqtSignal()  # 请求添加新本地命令
    split_horizontal_requested = pyqtSignal()  # 请求左右分屏
    split_vertical_requested = pyqtSignal()  # 请求上下分屏
    close_split_requested = pyqtSignal()  # 请求关闭当前分屏
    move_split_left_requested = pyqtSignal()  # 请求将当前分屏向左移动
    move_split_up_requested = pyqtSignal()  # 请求将当前分屏向上移动
    rename_split_requested = pyqtSignal()  # 请求重命名当前分屏（显示/修改顶部标题栏）
    # 拖着窗格顶部的把手离开了阈值：请求主窗口开始"挪窗格"（参数是全局坐标）
    pane_drag_requested = pyqtSignal(QPoint)
    # 就地改名提交了一个非空名称：主窗口据此记进"本项目常用名称"
    split_label_committed = pyqtSignal(str)
    # 右键窗格把手：请求主窗口弹窗格菜单（参数是全局坐标）
    pane_menu_requested = pyqtSignal(QPoint)
    attention_requested = pyqtSignal()  # 疑似本轮命令/Claude 执行完毕（输出停顿），请求导航提醒
    interaction_requested = pyqtSignal()  # 终端响铃（BEL）：程序正在等待用户操作（如 Claude 确认提示）
    alert_matched = pyqtSignal(str)  # 输出命中提醒规则（参数=命中的模式文本）
    output_active_changed = pyqtSignal(bool)
    attention_reset = pyqtSignal()
    _output_activity = pyqtSignal(int, object)  # 一批输出已处理（参数=字节数）：在 GUI 线程重置空闲计时器
    _refresh_requested = pyqtSignal()
    _history_grew = pyqtSignal(int)  # feed 新增历史行数：读取线程 marshal 回 GUI 线程做回滚位置补偿
    scrollback_pressure_changed = pyqtSignal(int)  # 回滚历史"卡顿压力"等级变化（0 无 / 1 琥珀 / 2 红）
    _reflow_finished = pyqtSignal(int, float)  # 后台 reflow 完成（行数, 毫秒）：worker 线程 marshal 回 GUI 收尾
    _search_finished = pyqtSignal(int, object)  # 后台全历史搜索完成（序号, 匹配列表）

    # scrollback 压力：用"预测 reflow 耗时 = 历史行数 × 实测每行毫秒"判定，超阈值才提示，
    # 因此内容窄 / 机器快时即使顶到上限也不会误亮（避免按行数比例造成的常驻红点）。
    _SCROLLBACK_AMBER_MS = 80    # 预测 reflow ≥ 80ms → 琥珀（开始有感）
    _SCROLLBACK_RED_MS = 200     # 预测 reflow ≥ 200ms → 红（明显卡，建议清空）

    # 大历史 reflow 移出 GUI 线程：预测耗时 ≥ 阈值时提交到共享后台线程
    # （与 feed 用同一把 _screen_lock 互斥），期间 paintEvent 沿用旧缓存
    # 贴图不阻塞；完成后经 _reflow_finished 信号回 GUI 线程收尾。
    # 低于阈值保持原同步路径（几 ms 内完成，语义不变、测试友好）。
    # 共享单 worker 还顺带把"全局缩放对多个分屏各来一次 reflow"串行到
    # 后台排队执行，GUI 线程全程不冻结。
    # STELLAR_SYNC_REFLOW=1 → 强制全部同步（排障回退开关）。
    _ASYNC_REFLOW_MIN_MS = 30.0
    _ASYNC_REFLOW_ENABLED = os.environ.get('STELLAR_SYNC_REFLOW', '0') != '1'
    _reflow_executor = None            # 全类共享的单线程 executor（懒创建）
    _reflow_executor_lock = threading.Lock()
    _search_executor = None            # 全历史搜索的单线程 executor（懒创建，与 reflow 分开排队）

    # 是否在后端读取线程上直接解析（feed），而不是 marshal 到 GUI 线程。
    # 默认 True（2026-07 起）：多个终端的 pyte 解析在各自读取线程并行，
    # 不再争抢唯一的 GUI 线程——多窗口 tmux/远程高频输出卡顿的根治。
    # 前提是所有 screen 读取点持 _screen_lock、QTimer 类操作经信号回 GUI，
    # 已经完整并发审计 + 压测（见 tests/test_parse_reader_thread.py、
    # tests/test_screen_lock_concurrency.py）。
    # 环境变量可强制两个方向（优先级最高，便于 A/B 回退）：
    #   STELLAR_PARSE_OFF_GUI=0 → 强制关（回到 GUI 线程解析）
    #   STELLAR_PARSE_OFF_GUI=1 → 强制开
    PARSE_ON_READER_THREAD = os.environ.get('STELLAR_PARSE_OFF_GUI', '1') != '0'

    # 单次持 _screen_lock feed 的最大字符数。读取端把高速输出攒到 256KB 一块，
    # pyte 整块 feed 要 200~300ms，paintEvent/滚动在锁上等同样久；按 16K 分片
    # 后每次持锁 ~15ms，片间让 GUI 线程插队（实测 16KB 纯文本 15~18ms）。
    _FEED_SLICE_CHARS = 16 * 1024
    _FEED_SLICE_YIELD_S = float(os.environ.get('STELLAR_FEED_SLICE_YIELD_S', '0.001'))

    # 输出规则提醒（进程级共享，由 MainWindow 从配置载入）：输出命中任一
    # 正则 → alert_matched 信号（标签红点 + 导航提醒）。典型用途：后台
    # 标签里 claude 跑测试崩了（Traceback/FAILED），人在别的 tab 不知道。
    ALERT_RULES_ENABLED = True
    _ALERT_COMPILED = []          # [(pattern_str, compiled_regex)]
    _ALERT_MUTE_SECONDS = 30      # 命中后静默窗口，避免同一事故连环提醒

    @classmethod
    def set_output_alert_rules(cls, patterns, enabled: bool):
        """编译并安装提醒规则（对所有终端立即生效）。非法正则跳过并记日志。"""
        compiled = []
        for p in patterns or []:
            p = (p or '').strip()
            if not p:
                continue
            try:
                compiled.append((p, re.compile(p, re.MULTILINE)))
            except re.error as e:
                logger.warning("invalid alert pattern %r skipped: %s", p, e)
        # 新窗口也会加载全局配置。仅规则真的变化时才让各终端丢弃旧上下文。
        if (cls.ALERT_RULES_ENABLED == bool(enabled)
                and [p for p, _ in compiled] == [p for p, _ in cls._ALERT_COMPILED]):
            return
        cls._ALERT_COMPILED = compiled
        cls.ALERT_RULES_ENABLED = bool(enabled)

    # 每个终端的 scrollback（历史回滚）行数上限。pyte 用 deque(maxlen) 在构造时定死，
    # 所以只对「之后新建」的终端生效。值越大越占内存、resize reflow 越慢（O(历史行数)）。
    # 进程级共享：由 MainWindow 从配置读出后覆盖；可在设置里改。
    SCROLLBACK_LINES = 5000
    # Recording is separate from the parsed screen; keep recent output if GUI stalls.
    _OUTPUT_BUFFER_MAX_CHARS = 1024 * 1024

    # 鲜艳的终端颜色 - One Dark Pro 风格
    DEFAULT_COLORS = {
        "black": "#5c6370",
        "red": "#e06c75",
        "green": "#98c379",
        "brown": "#e5c07b",
        "yellow": "#e5c07b",
        "blue": "#61afef",
        "magenta": "#c678dd",
        "cyan": "#56b6c2",
        "white": "#abb2bf",
        "default": "#abb2bf",
    }

    BRIGHT_COLORS = {
        "black": "#7f848e",
        "red": "#f44747",
        "green": "#b5cea8",
        "brown": "#dcdcaa",
        "yellow": "#dcdcaa",
        "blue": "#9cdcfe",
        "magenta": "#d4a0ff",
        "cyan": "#4ec9b0",
        "white": "#ffffff",
    }

    # 复制拼接时用于识别「新的结构行」（列表项/有序列表/标题/引用）。
    # 这类行即使上一行被填满，也不应被并入上一行，必须保留换行。
    # （实现移至模块级，供 merge_extracted_lines 纯函数共用；此处保留类属性别名）
    _LIST_MARKER_RE = _LIST_MARKER_RE

    # 预编译正则表达式（用于过滤不支持的转义序列）
    _RE_SYNC_OUTPUT = re.compile(r'\x1b\[\?2026[hl]')
    _RE_KITTY_KEYBOARD = re.compile(r'\x1b\[[\?<>=]+u')
    # 注意：\x1b[>…c/m/u/q 必须在 feed 前剥掉——pyte 的 CSI 解析会忽略 '>'，
    # 把 \x1b[>4;2m 当成 SGR 4;2、把 \x1b[>c 当成主 DA 查询。
    _RE_TERMINAL_QUERY = re.compile(r'\x1b\[>[\d;]*[cmuq]')
    _RE_CURSOR_STYLE = re.compile(r'\x1b\[\d* q')  # DECSCUSR: CSI Ps SP q
    _RE_OUTPUT_EVENT = re.compile(
        r'\x1b\]8;[^;\x07\x1b]*;(?P<link>[^\x07\x1b]*)(?:\x07|\x1b\\)'
        r'|\x1b_G(?P<graphics>[^\x07\x1b]*)(?:\x07|\x1b\\)')
    _RE_COMMAND_MARK = re.compile(r'\x1b\]133;([CD])(?:;([^\x07\x1b]*))?(?:\x07|\x1b\\)')
    _RE_OSC_TITLE = re.compile(r'\x1b\][012];[^\x07\x1b]*(?:\x07|\x1b\\)')
    # 捕获所有其他未处理的 OSC 序列 (OSC 7=CWD, 133=shell integration 等)
    # 防止 Linux 上 shell 发送的 OSC 序列中的数字泄漏到显示缓冲区
    _RE_OSC_OTHER = re.compile(r'\x1b\](?!8;)\d+;[^\x07\x1b]*(?:\x07|\x1b\\)')
    _RE_DA2_QUERY = re.compile(r'\x1b\[>0?c')        # Secondary DA 查询
    # OSC 10/11/12 颜色查询（\x1b]11;?\x07 或 ST 结尾）：TUI 借此探测终端是
    # 深色还是浅色底（Claude Code、neovim、delta 等按 OSC 11 自动选配色）
    _RE_OSC_COLOR_QUERY = re.compile(r'\x1b\](1[012]);\?(\x07|\x1b\\)')
    _RE_XTVERSION_QUERY = re.compile(r'\x1b\[>\d*q')  # XTVERSION 查询
    # DCS (Device Control String): \x1bP ... ST — pyte 不支持，内容会泄漏到显示缓冲区
    # APC (Application Program Command): \x1b_ ... ST
    # PM (Privacy Message): \x1b^ ... ST
    # ST = \x07 或 \x1b\\
    _RE_DCS = re.compile(r'\x1bP[^\x1b]*(?:\x1b\x5c|\x07)')
    _RE_APC = re.compile(r'\x1b_(?!G)[^\x1b]*(?:\x1b\x5c|\x07)')
    _RE_PM = re.compile(r'\x1b\^[^\x1b]*(?:\x1b\x5c|\x07)')

    # 终端内容边距（像素），左右各 PADDING，上下各 PADDING
    PADDING = 8

    # 分屏自定义标题栏高度（仅在用户设置了名称后才占用此高度，默认 0）
    HEADER_HEIGHT = 22

    # 右缘覆盖式垂直滚动条宽度（像素）
    SCROLLBAR_WIDTH = 10

    # 原始输出诊断捕获（调试用）
    _debug_capture_enabled = False
    _debug_capture_file = None

    # 媒体文件扩展名集合（类级别，避免重复创建）
    _AUDIO_EXTENSIONS = frozenset({'.wav', '.mp3', '.m4a', '.ogg', '.flac', '.webm', '.aac'})
    _VIDEO_EXTENSIONS = frozenset({'.mp4', '.mov', '.avi', '.mkv', '.wmv', '.flv', '.m4v', '.mpeg', '.mpg'})
    _IMAGE_EXTENSIONS = frozenset({'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.svg', '.ico'})

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setLayoutDirection(Qt.LayoutDirection.LeftToRight)

        # 跨平台终端后端
        self._backend: Optional[TerminalBackend] = None
        self._signal_bridge: Optional[TerminalSignalBridge] = None

        # 工作目录（用于自动启动终端时）
        self._working_dir: Optional[str] = None

        # 分屏自定义标签：None 表示未命名（默认不显示标题栏，不占用顶部空间）
        self._split_label: Optional[str] = None
        self._header_h = 0           # 顶部标题栏当前占用的像素高度（0 = 隐藏）
        self._header_bar = None      # 标题栏 overlay 控件（首次命名时才创建）
        self._header_label = None
        self._header_clear_btn = None
        self._header_rename_btn = None
        self._inline_rename_editor = None
        # 所在标签页有 ≥2 个窗格时显示顶部把手（拖它可以把窗格挪到任意位置）
        self._pane_handle_visible = False

        # 终端尺寸（限制行数减少空白）
        self.term_cols = 120
        self.term_rows = 30

        # 屏幕状态锁：保护 self.screen / self.stream 的并发访问。当前所有 pyte
        # 解析(feed)与多数读取都在 GUI 线程，唯一的跨线程读取者是 openai_server 的
        # HTTP worker（读 screen.display/buffer）——它过去无锁，与 GUI 的 feed 竞争。
        # 用可重入锁(RLock)：同线程内嵌套读取(render→helper)不会自锁；后续把 feed
        # 挪到读取线程时，这把锁即提供真正的互斥。
        self._screen_lock = threading.RLock()
        self._output_cancelled = threading.Event()
        self._retryable_quick_commands = []
        self._startup_input = []
        self._exec_notifier = None
        self._failed_process_start = None
        self._preset_delivery = None
        self._pending_process_start = None
        self._ssh_recovery = None
        self._process_start_token = None
        self._has_started_process = False
        # 显示路径用的历史行数缓存：异步 reflow worker 持锁期间滚动条/滚轮
        # 不必在锁上等（见 _get_history_count）
        self._history_count_cached = 0
        self._cwd_backend = None
        self._cwd_cached = None
        self._cwd_future = None
        self._cwd_retry_after = 0.0
        # 手势期间的历史快照（仅 GUI 线程，见 _history_gesture）
        self._gesture_history = None

        # 调度用保守估值。压力提醒只用实测值，避免恢复长历史时直接报警。
        self._reflow_ms_per_line = 0.04
        self._pressure_ms_per_line = 0.0
        # 异步 reflow 状态（详见类属性 _ASYNC_REFLOW_* 的注释）
        self._reflow_inflight = False   # 后台 worker 是否在跑（GUI 线程独占读写）
        self._reflow_scaling = False    # paintEvent 是否走"旧缓存贴图"模式
        self._pending_shrink_rows = False  # 行数变小待处理（收尾时提示符归顶）
        self._prepared_alt_resize = None
        self._reflow_finished.connect(self._on_reflow_finished)
        self._search_finished.connect(self._on_search_finished)
        self._scrollback_level = 0
        self._scrollback_dot_btn = None  # 右上角"清空 scrollback"指示点（懒创建）
        self._scrollback_dot_shown_level = 0  # 指示点当前已渲染的等级（避免每帧重设样式）

        # pyte终端模拟 - 历史记录限制（默认 5000 行，可在设置里改；越大越占内存、
        # resize reflow 越慢）。使用兼容性修复类，解决新版 pyte 的参数问题。
        self.screen = CompatibleHistoryScreen(self.term_cols, self.term_rows,
                                              history=TerminalWidget.SCROLLBACK_LINES)
        self.screen.set_mode(pyte.modes.LNM)  # 换行模式
        self.screen.set_mode(pyte.modes.DECAWM)  # 自动换行模式
        self.screen.set_mode(pyte.modes.DECTCEM)  # 显示光标

        # 恢复正常的pyte行为 - 不再干预清除操作
        # Claude Code的TUI需要正常的清除功能才能正确显示
        # DSR/DA 应答：pyte 在流内原位触发 report_device_* 钩子 → 这里写回进程
        # （经方法转发而非直接绑 _write_to_backend，测试里替换 _write_to_backend 仍生效）
        self.screen.process_input_writer = self._forward_process_input
        # 鼠标/焦点上报模式由 screen 的 set_mode/reset_mode 钩子追踪（跨块可靠），
        # feed 后按代数同步到 widget 属性（terminal_mouse/scroll 读 widget 属性）
        self._tracked_mode_gen_seen = self.screen._tracked_mode_gen
        self.stream = pyte.Stream(self.screen)
        # pyte 在 UTF-8 模式（默认）下会刻意忽略 DEC 特殊图形字符集
        # （ESC(0 / ESC)0 指定与 SI/SO 切换），而 ncurses 在
        # TERM=xterm-256color 下画边框/线条（curses ACS_*、stdscr.border()）
        # 全靠这套序列 → 表现为边框显示成字母 lqkxmj。真实终端（xterm/iTerm2）
        # 在 UTF-8 下也支持该字符集。我们喂给 Stream 的本来就是已解码的 str
        # （解码在 _on_output 之前完成），关掉 use_utf8 只是放行字符集处理，
        # 不影响任何解码行为。
        self.stream.use_utf8 = False

        # 字体设置 - 使用真正的等宽字体，按平台选择最佳字体
        if sys.platform == "darwin":
            # macOS: Monaco → Menlo → SF Mono
            self.term_font = QFont("Monaco", 12)
            self.term_font.setStyleHint(QFont.StyleHint.Monospace)
            self.term_font.setFixedPitch(True)
            font_info = QFontInfo(self.term_font)
            if font_info.family().lower() != "monaco":
                self.term_font = QFont("Menlo", 12)
                self.term_font.setStyleHint(QFont.StyleHint.Monospace)
                self.term_font.setFixedPitch(True)
        elif sys.platform == "win32":
            # Windows: Cascadia Mono → Consolas
            self.term_font = QFont("Cascadia Mono", 12)
            self.term_font.setStyleHint(QFont.StyleHint.Monospace)
            self.term_font.setFixedPitch(True)
            font_info = QFontInfo(self.term_font)
            if "cascadia" not in font_info.family().lower():
                self.term_font = QFont("Consolas", 12)
                self.term_font.setStyleHint(QFont.StyleHint.Monospace)
                self.term_font.setFixedPitch(True)
        else:
            # Linux: 使用 setFamilies 设置字体优先级列表，确保找到真正的等宽字体
            linux_mono_fonts = [
                "DejaVu Sans Mono",   # 几乎所有 Linux 发行版都有
                "Liberation Mono",     # Fedora/RHEL 常见
                "Noto Sans Mono",      # Noto 字体族
                "Ubuntu Mono",         # Ubuntu 默认
                "Fira Code",           # 流行的编程字体
                "Source Code Pro",     # Adobe 出品
                "Hack",               # 编程字体
                "Droid Sans Mono",    # Android/早期 Linux
                "Consolas",           # 如果安装了 Windows 字体
                "Courier New",        # 最后的后备
            ]
            self.term_font = QFont(linux_mono_fonts[0], 12)
            self.term_font.setStyleHint(QFont.StyleHint.Monospace)
            self.term_font.setFixedPitch(True)
            self.term_font.setFamilies(linux_mono_fonts)

        # 验证字体是否真正等宽（数字和字母宽度一致）
        fmf = QFontMetricsF(self.term_font)
        w_advance = fmf.horizontalAdvance('W')
        digit_advance = fmf.horizontalAdvance('0')
        if abs(w_advance - digit_advance) > 1.0:
            # 字体不是真正等宽，强制使用 monospace 通用族
            self.term_font = QFont("monospace", 12)
            self.term_font.setStyleHint(QFont.StyleHint.Monospace)
            self.term_font.setFixedPitch(True)

        self._default_term_font = QFont(self.term_font)
        self.independent_font_size = False

        # 缓存 QFontMetrics（避免 paintEvent 中重复创建）
        self._font_metrics = QFontMetrics(self.term_font)

        # 计算字符尺寸（初始值，showEvent时会重新计算）
        self._calculate_char_size()

        # UTF-8 增量解码器 - 正确处理跨数据块的多字节字符
        self._utf8_decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self._sequence_buffer = TerminalSequenceBuffer()
        self._shell_command_state = None

        # 输入缓冲
        self.input_buffer = ""

        # 输入法预编辑文本（正在输入的拼音等）
        self._preedit_string = ""

        # 光标闪烁
        self.cursor_visible = True
        self.cursor_timer = QTimer(self)
        self.cursor_timer.timeout.connect(self._toggle_cursor)
        self.cursor_timer.setInterval(530)
        self._timers_paused = False
        self._resume_timer = QTimer(self)
        self._resume_timer.setSingleShot(True)
        self._resume_timer.timeout.connect(self._resume_if_active)
        self._ime_focus_timer = QTimer(self)
        self._ime_focus_timer.setSingleShot(True)
        self._ime_focus_timer.timeout.connect(self._update_focused_ime)

        # 内容变化标志（脏标记）
        self._content_dirty = False


        # 双缓冲缓存 - 避免每次paintEvent都重绘
        self._cache_pixmap: Optional[QPixmap] = None
        self._cache_valid = False

        # 显示信息缓存 - 避免 paintEvent 中重复计算
        self._display_info = {
            'history_count': 0,
            'total_lines': 0,
            'display_start': 0,
            'valid': False
        }

        # 刷新定时器 - 只在有变化时重绘，降低频率
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.timeout.connect(self._conditional_update)
        self._last_refresh_ns = 0

        # 输出记录缓冲区 - 批量发送以减少信号开销
        self._output_buffer = deque()
        self._output_buffer_chars = 0
        self._output_buffer_truncated = False
        # 保护 _output_buffer：读取线程 append、GUI 定时器换出，二者需互斥，
        # 否则 join 与 clear 之间 append 的块会被 clear 抹掉 → 录制丢字
        self._output_buffer_lock = threading.Lock()
        self._output_buffer_timer = QTimer()
        self._output_buffer_timer.timeout.connect(self._flush_output_buffer)
        self._output_buffer_timer.setSingleShot(True)
        self._output_buffer_timer.setInterval(100)

        # Resize 防抖定时器 - 避免拖拽时频繁重绘导致闪烁
        self._pty_retry_timer = QTimer(self)
        self._pty_retry_timer.setSingleShot(True)
        self._pty_retry_timer.timeout.connect(self._retry_pty_size)
        self._pty_retries = 0
        self._resize_timer = QTimer()
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(self._do_resize_update)
        self._resize_pending = False  # 是否有待处理的 resize
        self._last_resize_size = None  # 记录最后的窗口大小
        # 弹簧/动画等「连续 resize」期间：只把旧缓存缩放贴图，不每帧重建整屏，
        # 避免全屏字符重绘造成的卡顿。动画结束由 set_fast_resize(False) 触发一次重建。
        self._fast_resize = False

        # 「执行完毕」检测：输出持续一阵后停顿 ≥ IDLE_MS 视为本轮命令/Claude 执行完毕。
        # Claude 思考/工作时 spinner 会持续刷新输出 → 计时器不断重置，不会误判；
        # 真正停下来才触发。响铃（BEL）则即时触发（见 _on_output）。
        self._activity_idle_timer = QTimer()
        self._activity_idle_timer.setSingleShot(True)
        self._activity_idle_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._activity_idle_timer.timeout.connect(self._check_activity_deadline)
        self._activity_deadline_ns = 0
        # AutoConnection：同线程发射→直连；读取线程发射→自动排队到 GUI 线程，
        # 保证 _activity_idle_timer.start() 始终在 GUI 线程执行。
        self._output_activity.connect(self._on_output_activity)
        self._refresh_requested.connect(self._schedule_refresh)
        # scroll_offset 只由 GUI 线程读写：读取线程 feed 新增历史行时经此信号
        # marshal 回 GUI 做回滚位置补偿，避免两线程并发改 scroll_offset
        self._history_grew.connect(self._on_history_grew)
        self.output_marker_enabled = True
        self._had_output_activity = False
        self.output_bytes = 0
        self._activity_bytes = 0
        self._ACTIVITY_IDLE_MS = 1500
        # 是否有"待结算"的用户命令（提交过回车后置位，提醒发出时消费）。
        # 没有它时输出停顿不算执行完毕，避免 TUI 闲置动画产生假提醒。
        self._pending_user_command = False
        # 上次检测到的交互提示签名：同一个确认框在 TUI 周期性重绘下会反复触发
        # 停顿结算，凭签名去重，只对"新出现"的提示发 interaction_requested。
        self._last_interaction_sig = None

        # 设置
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(80, 40)
        # 防止 sizeHint 与 term_cols/term_rows 形成反馈循环导致 resize 震荡
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        # Enable composition when a process starts accepting input.
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, False)
        # 声明本 widget 完全不透明，避免 Qt 在 paintEvent 前绘制父/兄弟 widget 的内容
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

        # 背景色和前景色 - One Dark Pro 风格
        self.bg_color = QColor("#282c34")
        self.fg_color = QColor("#abb2bf")

        # 滚动支持
        self.scroll_offset = 0  # 向上滚动的行数（0表示在底部）
        self._scroll_accum = 0.0  # 滚轮滚动的小数累加器（用于半行滚动）
        # 备用屏幕里把滚轮转发给 TUI 时的小数累加器：触控板一次轻扫会发几十个
        # 高分辨率小事件，逐个转成一格滚轮就会快得离谱，必须攒够一行再发
        self._app_wheel_accum = 0.0
        self._rendered_display_start = 0  # 上次实际渲染时使用的 display_start

        # 图片路径前缀设置（用于 Gemini 等需要 @ 前缀的工具）
        self.image_prefix_enabled = False

        # 图片保存位置设置（True=工作目录，False=系统临时目录）
        self.image_save_local = True

        # SSH 标签：粘贴的图片在上传远端期间挂起的 (本地路径 → 前缀/后缀)
        self._pending_remote_pastes = {}
        self._pending_image_saves = {}
        self.remote_upload_done.connect(self._on_remote_upload_done)
        self._remote_paste_finished.connect(self._on_remote_paste_finished)
        self._image_save_finished.connect(self._on_image_save_finished)
        self._paste_thumbnails = []
        self._paste_edit = None
        self._thumbnail_ready.connect(self._accept_thumbnail)
        self._clipboard_text_ready.connect(self._start_next_clipboard_probe, Qt.ConnectionType.QueuedConnection)

        # API 服务器输出监听（只有启用时才发射 raw_output_received 信号）
        self._api_output_enabled = False

        # 字符宽度校准标志
        self._needs_calibration = True

        # 双击 Ctrl+C 检测（用于强制退出 TUI 应用）
        self._last_ctrl_c_time = 0
        self._ctrl_c_interval = 0.5  # 500ms 内按两次视为双击

        # 颜色缓存（避免重复创建 QColor 对象）
        # 普通 dict + 满员整体清空：这些键空间实际都很小（调色板颜色、
        # 屏上出现过的字符），远到不了上限；LRU 的 move_to_end 反而是
        # 渲染热循环里每次命中的白付开销（profile 实测占比可观）
        self._color_cache = {}
        # 宽字符缓存（避免重复调用 unicodedata.east_asian_width）
        self._wide_char_cache = {}
        # 可见性调整后的颜色缓存
        self._visible_color_cache = {}
        # 缓存上限（超限整体清空，护栏用，正常永远打不到）
        self._WIDE_CHAR_CACHE_MAX = 8192
        self._COLOR_CACHE_MAX = 4096

        # 增量重绘状态：上次整屏渲染的几何/内容快照 + 主题代号。
        # 状态完全一致且在底部（无回滚）时，只重绘 pyte 标脏的行。
        self._last_render_state = None
        self._render_epoch = 0
        self._scroll_blit_hits = 0  # 回看滚动走 pixmap 平移复用的次数（调试/测试用）

        # 实例级别的终端颜色（支持主题切换）
        self._current_colors = self.DEFAULT_COLORS.copy()
        self._current_bright_colors = self.BRIGHT_COLORS.copy()

        # 鼠标选择相关（使用绝对行号，支持跨页选择）
        self._selection_start = None  # (absolute_row, col) 选择起点
        self._selection_end = None    # (absolute_row, col) 选择终点
        self._tui_selection = None    # 全屏应用滚动选择的不可变行快照
        self._is_selecting = False    # 是否正在选择
        self._ignore_left_release = False
        self._click_origin = None
        self._shift_extend_click = False  # 本次按下是否为 Shift+点击扩展选区
        self._shift_extend_pending = False  # Shift+按下后待定：拖动→新建，纯点击→扩展
        self._shift_press_cell = None     # Shift+按下时的绝对格（拖动时作为新选区起点）
        self._select_all_mode = False  # 是否为全选模式（包括历史记录）
        self._selection_color = QColor(100, 149, 237, 100)  # 选区高亮颜色（半透明蓝色）
        self._cursor_color = QColor(200, 200, 200, 180)  # 光标颜色

        # 设置鼠标光标为文本选择样式
        self.setCursor(Qt.CursorShape.IBeamCursor)
        # 启用鼠标跟踪，使按住修饰键悬停在 URL 上时能显示手型光标
        self.setMouseTracking(True)
        self._hover_cursor_on = False  # 当前是否处于 URL 手型悬停状态
        self._pressed_url = None
        # 打开 URL 的修饰键：macOS 上 ControlModifier 对应 ⌘(Cmd)，再额外支持 Alt/Option
        self._URL_CLICK_MODIFIERS = (
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
        )

        # 搜索相关
        self._search_bar = None
        self._search_matches = []  # [(abs_row, col, col_span), ...] 绝对行号（含历史）
        self._current_match_index = -1
        self._search_highlight_color = QColor(255, 255, 0, 150)  # 黄色高亮
        self._search_current_color = QColor(255, 165, 0, 180)  # 当前匹配项橙色
        # 全历史搜索：输入防抖 + 历史行文本提取缓存
        self._search_pending_text = ""
        self._search_seq = 0            # 每次发起搜索 +1；worker 结果带回序号，过期即丢
        self._search_cache_lock = threading.Lock()  # _search_line_cache 由 worker 写、GUI 清
        self._output_revision = 0
        self._search_inflight = None
        self._search_boundary = None
        self._search_refresh_timer = QTimer(self)
        self._search_refresh_timer.setSingleShot(True)
        self._search_refresh_timer.timeout.connect(self._refresh_search)
        self._search_debounce_timer = QTimer()
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.timeout.connect(self._perform_search)
        # Weak row references prevent search from extending scrollback lifetime.
        self._search_line_cache = OrderedDict()
        self._SEARCH_LINE_CACHE_MAX = min(30000, self.screen.history.size)

        # 命令标记：用户按 Enter 提交命令时记录的行位置（累计行号坐标，
        # 不随历史 deque 丢头失效；换算见 _current_mark_positions）。
        # Alt+↑/↓ 在标记间跳转，滚动条画刻度。
        self._command_marks = []
        self._COMMAND_MARKS_MAX = 500

        # 输出规则提醒：跨块尾缓冲（模式可能被读取分块切开）+ 静默截止时刻。
        # 只由输出线程读写（单读取线程），按键解除静默来自 GUI 线程——竞态无害
        self._alert_rules_seen = self._ALERT_COMPILED
        self._alert_tail = ''
        self._pending_alert_word = None
        self._alert_repaint = None
        self._alert_muted_until = 0.0

        # 垂直滚动条：覆盖在右缘的子控件，不参与布局（终端为自绘 widget）
        self._scrollbar_syncing = False  # 防止 setValue/setRange 触发信号回环
        self._v_scrollbar = _MarkScrollBar(Qt.Orientation.Vertical, self)
        self._v_scrollbar.marks_fraction_provider = self._mark_fractions
        self._v_scrollbar.setFixedWidth(self.SCROLLBAR_WIDTH)
        self._v_scrollbar.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._v_scrollbar.hide()
        self._v_scrollbar.valueChanged.connect(self._on_scrollbar_value_changed)
        self._apply_scrollbar_style()

        # 预编辑文本颜色缓存（避免 paintEvent 中重复创建）
        self._preedit_bg_color = QColor(60, 70, 90, 220)
        self._preedit_fg_color = QColor(255, 255, 100)
        self._preedit_underline_pen = QPen(QColor(255, 255, 100), 2)

        # 双击/三击选择
        self._click_count = 0
        self._last_click_time = 0
        self._last_click_pos = None
        self._double_click_interval = 0.4  # 400ms

        # 已清理标记：cleanup() 后置 True，鼠标事件处理器据此提前返回
        self._cleaned_up = False

        # 自动滚动（拖动选择时）
        self._auto_scroll_timer = QTimer()
        self._auto_scroll_timer.timeout.connect(self._auto_scroll_tick)
        self._auto_scroll_direction = 0  # -1: 向上, 0: 不滚动, 1: 向下
        self._auto_scroll_pull = 0  # 鼠标拉出边缘的距离（像素），用于自适应速度
        self._last_mouse_pos = None  # 记录最后的鼠标位置

        # 启用拖拽
        self.setAcceptDrops(True)

        # 鼠标模式跟踪（TUI 程序如 Gemini 会启用鼠标模式）
        self._mouse_mode = False  # 是否启用了鼠标报告模式
        self._mouse_mode_click = False  # 当前点击是否在鼠标模式下发起
        # 是否把鼠标「点击/拖动」转发给开启鼠标上报的程序（如 Claude Code 选项菜单、
        # lazygit、fzf、htop）。默认关闭：避免在 Claude Code 里误点选项。滚轮上报不受此
        # 开关影响（另有单独路径）。由主窗口按用户设置下发。
        self._mouse_click_forward_enabled = False
        # 焦点上报（\x1b[?1004h）跟踪：Claude Code / Ink 类 TUI 默认**不开**鼠标上报，
        # 但会无条件开焦点上报。把它当作"前台是全屏 TUI、不是行编辑器"的标志——
        # 这类程序里单击绝不能再走"定位光标发方向键"（见 _move_cursor_to_click）。
        self._focus_report_mode = False

        # 快速命令提供者回调（由主窗口设置，返回预设列表）
        self.quick_commands_provider = None

        # 本地快速命令提供者回调（由主窗口设置，返回本地预设列表）
        self.local_quick_commands_provider = None


    def showEvent(self, event):
        """窗口显示时重新计算字符尺寸"""
        super().showEvent(event)
        self._resume_cursor_if_focused()
        # 窗口显示后重新计算，这时DPI等信息更准确
        self._calculate_char_size()
        self._sync_layout_size()
        # 分屏时新窗格可能在 splitter 布局完成前就收到首个 paintEvent（此时尺寸仍为 0，
        # paintEvent 会提前 return 而不填背景）；由于设了 WA_OpaquePaintEvent，未填的区域
        # 会透出桌面。这里在布局稳定后再强制重绘一次兜底——只是一次额外 paint，绝对安全。
        QTimer.singleShot(0, self.update)

    def hideEvent(self, event):
        super().hideEvent(event)
        if self.cursor_timer:
            self.cursor_timer.stop()
        # The screen owns the text and images. Recreate its DPR-sized raster on show.
        self._cache_pixmap = None
        self._painted_rows = None
        self._cache_valid = False

    def sizeHint(self):
        """返回固定的默认大小建议，不依赖当前 term_cols/term_rows。
        避免 sizeHint ↔ term_cols 反馈循环导致的 resize 震荡。
        实际大小由父布局（QSplitter/QTabWidget）决定。
        """
        from PyQt6.QtCore import QSize
        return QSize(800, 600)

    def _resume_cursor_if_focused(self):
        if self._has_started_process and not self._accepts_process_input():
            return
        if (self.cursor_timer and not self._timers_paused and self.isVisible()
                and self.hasFocus() and not self.cursor_timer.isActive()):
            self.cursor_timer.start()

    def _toggle_cursor(self):
        """切换光标可见性 - 只更新光标区域，不重建整个缓存"""
        if self.scroll_offset or not self.hasFocus() or not self.isVisible():
            return
        if not self._screen_lock.acquire(blocking=False):
            return
        try:
            cursor = self.screen.cursor
            if cursor.hidden or not (0 <= cursor.x < self.term_cols and 0 <= cursor.y < self.term_rows):
                return
            x, width = self._col_tile(cursor.x)
            y, height = self._row_tile(cursor.y)
        finally:
            self._screen_lock.release()
        self.cursor_visible = not self.cursor_visible
        self.update(x, y, width, height)

    def _schedule_refresh(self):
        if self.refresh_timer is not None and not self.refresh_timer.isActive():
            # Keep the existing frame cadence during a burst without waking
            # again to check for output after the last frame.
            period = 200 if self._timers_paused else 50
            elapsed = (time.monotonic_ns() - self._last_refresh_ns) // 1_000_000
            self.refresh_timer.start(max(1, period - elapsed) if elapsed < period * 2 else period)

    def _conditional_update(self):
        """条件刷新 - 只在内容变化时重绘"""
        if not self._content_dirty:
            return
        self._last_refresh_ns = time.monotonic_ns()
        self._invalidate_render_cache()
        # 内容增长可能改变 scrollback 压力等级（节流到刷新频率，开销仅一次乘法）
        self._update_scrollback_level()

    def _update_terminal_size(self):
        """根据窗口大小更新终端尺寸"""
        if getattr(self, '_cleaned_up', False) or self.width() <= 0 or self.height() <= 0:
            return

        # 在高 DPI 屏幕上，__init__ 中通过 QFontMetricsF(font) 计算的 char_width
        # 可能使用默认 96 DPI，与实际渲染 DPI 不符（如 200% 缩放时差 2 倍）。
        # 每次 resize 都通过临时 QPixmap + QPainter 验证真实字符宽度。
        from PyQt6.QtGui import QPixmap, QPainter
        _pix = QPixmap(1, 1)
        _painter = QPainter(_pix)
        _painter.setFont(self.term_font)
        _fm = _painter.fontMetrics()
        real_cw, real_ch, real_ascent = self._terminal_cell_metrics(_fm)
        _painter.end()
        if real_cw > 1 and (
            abs(real_cw - self.char_width) > 0.5
            or abs(real_ch - self.char_height) > 0.5
            or abs(real_ascent - self.char_ascent) > 0.5
        ):
            logger.debug(
                f"[Terminal] DPI/CJK metrics fix: "
                f"{self.char_width:.1f}x{self.char_height:.1f} -> {real_cw:.1f}x{real_ch:.1f}"
            )
            self.char_width = real_cw
            self.char_height = real_ch
            self.char_ascent = real_ascent

        p2 = self.PADDING * 2  # 左右/上下边距总和
        # 计算可用宽度
        available_width = self.width() - p2
        # 允许更小的列数以支持分屏（最小 20 列）
        new_cols = max(20, int(available_width / self.char_width))
        # 使用实际窗口计算的行数（顶部标题栏会额外占用 _header_h）
        available_height = self.height() - p2 - self._header_h
        # 允许更小的行数以支持分屏（最小 5 行）
        new_rows = max(5, int(available_height / self.char_height))

        if new_cols != self.term_cols or new_rows != self.term_rows:
            old_cols, old_rows = self.term_cols, self.term_rows
            self.term_cols = new_cols
            self.term_rows = new_rows
            if new_rows < old_rows:
                # 缩小后的"提示符归顶"整理延迟到 reflow 收尾（同步/异步共用）
                self._pending_shrink_rows = True

            if self._reflow_inflight:
                # 必须在读取历史（需要屏幕锁）之前检查，否则连续 resize
                # 会在这里等正在执行的后台 reflow，重新堵住 GUI。
                return

            if not self._screen_lock.acquire(blocking=not self._ASYNC_REFLOW_ENABLED):
                # 首次 resize 也可能撞上解析线程；先排到后台，不能为估算
                # 历史行数或小缓冲的同步 resize 而等待。worker 会取最新尺寸。
                self._start_async_reflow(self._history_count_cached + old_rows)
                return
            try:
                self._resize_screen(old_cols, old_rows, new_cols, new_rows)
            finally:
                self._screen_lock.release()

    def _resize_screen(self, old_cols, old_rows, new_cols, new_rows):
        """尺寸更新的同步/异步选择，调用方已经取得屏幕锁。"""
        # 备用屏幕仍会 reflow 被保存的主屏+历史，须用真实历史行数估算。
        reflow_lines = self._raw_history_count() + old_rows
        logger.debug(f"[Terminal] Size: {old_cols}x{old_rows} -> {new_cols}x{new_rows} (widget: {self.width()}x{self.height()}, char_w: {self.char_width:.1f})")
        predicted_ms = reflow_lines * self._reflow_ms_per_line
        if self._ASYNC_REFLOW_ENABLED and predicted_ms >= self._ASYNC_REFLOW_MIN_MS:
            self._start_async_reflow(reflow_lines)
            return

        _t0 = time.perf_counter()
        self.screen.resize(self.term_rows, self.term_cols)
        reflow_ms = (time.perf_counter() - _t0) * 1000.0
        self._history_count_cached = self._history_count_locked()
        self._finish_reflow(reflow_lines, reflow_ms)

    def _finish_reflow(self, reflow_lines: int, reflow_ms: float):
        """reflow 完成后的 GUI 线程收尾（同步路径与异步 worker 共用）。"""
        # 用本次实测校准"每行毫秒"（EMA）；样本够大才更新，避免小缓冲噪声
        if reflow_lines >= 300 and reflow_ms > 0:
            per = reflow_ms / reflow_lines
            self._reflow_ms_per_line = 0.6 * self._reflow_ms_per_line + 0.4 * per
            previous = self._pressure_ms_per_line
            self._pressure_ms_per_line = 0.6 * previous + 0.4 * per if previous else per
        self._update_scrollback_level()

        # reflow 重建了行对象、改变了历史长度：
        # - 渲染快照失配 → epoch 自增，保证下次走整屏重绘（增量重绘按
        #   _last_render_state 比对，行对象内容变化不会反映在 screen.dirty 里）
        # - 重排后搜索结果与列位置全部失效
        # - 回滚浏览位置 clamp 到新历史范围
        self._render_epoch += 1
        self._invalidate_search_rows()
        if self.scroll_offset > 0:
            self.scroll_offset = min(self.scroll_offset, self._get_history_count())

        # 缩小后若光标停在空闲提示符上、上方却残留一堆空行（常见于 claude-code 等
        # 退出后清屏但把光标留在低处的情形），把这些空行去掉，让提示符回到顶部。
        if self._pending_shrink_rows:
            self._pending_shrink_rows = False
            self._reflow_idle_prompt_to_top()

        # 更新PTY大小（子进程会收到 SIGWINCH，可能会发送完整重绘）
        self._update_pty_size()

        # 不主动 erase 可见 buffer：让 pyte 自然处理（保留旧内容直到子进程重写）。
        # 这样即使子进程不响应 SIGWINCH（如 bash 在提示符空闲、进程已退出等），
        # 也不会出现空白终端。少数 TUI 应用使用 CUF 增量重绘可能短暂出现"重影"，
        # 但这种情况极少且很快被新重绘覆盖，远好于内容完全消失。

        self._invalidate_render_cache()

    @classmethod
    def _get_reflow_executor(cls):
        """全类共享的 reflow 单线程 executor（懒创建）。

        单 worker：多个终端（如全局缩放时的各分屏）的 reflow 串行排队，
        避免并发 reflow 争抢 CPU；每个任务各自持有目标 widget 的
        _screen_lock，互不干扰。"""
        with cls._reflow_executor_lock:
            if cls._reflow_executor is None:
                from concurrent.futures import ThreadPoolExecutor
                cls._reflow_executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix='reflow')
            return cls._reflow_executor

    def _start_async_reflow(self, reflow_lines: int):
        """把 screen.resize 提交到后台线程；期间 paintEvent 走旧缓存贴图。"""
        self._reflow_inflight = True
        self._reflow_scaling = True
        TerminalWidget._get_reflow_executor().submit(
            self._reflow_worker, reflow_lines)

    def _reflow_worker(self, reflow_lines: int):
        """后台线程：持 _screen_lock 执行 reflow（与读取线程 feed 互斥）。

        目标尺寸在锁内读 term_rows/term_cols（GUI 线程可能已更新到更新的
        目标——直接 reflow 到最新值，减少续跑轮次）。"""
        reflow_ms = 0.0
        try:
            with self._screen_lock:
                if self._cleaned_up:
                    return
                rows, cols = self.term_rows, self.term_cols
                if (self.screen.lines, self.screen.columns) != (rows, cols):
                    _t0 = time.perf_counter()
                    if self.screen._in_alt_screen and self.screen._saved_main_buffer is not None:
                        self._prepared_alt_resize = self.screen.prepare_alt_resize(rows, cols)
                    else:
                        self.screen.resize(rows, cols)
                    reflow_ms = (time.perf_counter() - _t0) * 1000.0
                self._history_count_cached = self._history_count_locked()
        except Exception:
            logger.exception("[Terminal] async reflow failed")
        finally:
            try:
                self._reflow_finished.emit(reflow_lines, reflow_ms)
            except RuntimeError:
                pass  # widget 已销毁（C++ 对象没了），静默丢弃

    def _on_reflow_finished(self, reflow_lines: int, reflow_ms: float):
        """GUI 线程：后台 reflow 完成。尺寸已过期则续跑，否则收尾。"""
        if self._cleaned_up:
            self._prepared_alt_resize = None
            self._reflow_inflight = False
            self._reflow_scaling = False
            return
        if not self._screen_lock.acquire(blocking=False):
            # worker 结束后解析线程可能已经取得锁。收尾也不能同步等它；
            # 保留 inflight，让此期间的新 resize 只更新目标尺寸。
            QTimer.singleShot(50, lambda: self._on_reflow_finished(reflow_lines, reflow_ms))
            return
        try:
            self._reflow_inflight = False
            commit, self._prepared_alt_resize = self._prepared_alt_resize, None
            if commit is not None:
                commit(self.term_rows, self.term_cols)
            if (self.screen.lines, self.screen.columns) != (self.term_rows, self.term_cols):
                self._start_async_reflow(self._raw_history_count() + self.screen.lines)
                return
            self._reflow_scaling = False
            self._finish_reflow(reflow_lines, reflow_ms)
        finally:
            self._screen_lock.release()

    def _reflow_idle_prompt_to_top(self):
        """缩小终端后，若光标处于空闲提示符（其下方没有任何内容），但上方残留若干空行，
        则把这些顶部空行去掉，使提示符回到顶部，避免提示符上方出现大片空白。

        仅作用于主屏幕（非备用屏幕），且只在“光标行是最后一行有内容”的空闲场景执行，
        以免干扰正在主屏幕内增量重绘的程序。
        """
        screen = self.screen
        if getattr(screen, '_in_alt_screen', False):
            return
        # 整段（扫描 + 删行）都在锁内：读取线程的 feed 会往行 dict 插键，
        # 无锁迭代 buf[r].values() 会抛 "dictionary changed size during iteration"
        with self._screen_lock:
            self._reflow_idle_prompt_to_top_locked(screen)

    def _reflow_idle_prompt_to_top_locked(self, screen):
        buf = screen.buffer
        lines = screen.lines
        cy = screen.cursor.y
        if cy <= 0 or cy >= lines:
            return

        def is_blank(r):
            return all(c.data == ' ' for c in buf[r].values())

        # 光标下方必须全为空行（典型的空闲提示符）
        for r in range(cy + 1, lines):
            if not is_blank(r):
                return

        # 统计顶部连续空行数（不超过光标行）
        k = 0
        while k < cy and is_blank(k):
            k += 1
        if k <= 0:
            return

        # 借助 pyte 的 delete_lines 从顶部删除 k 行（底部自动补空行），再把光标上移 k 行。
        # bash 收到 SIGWINCH 后用 \r 原地重绘提示符，处理顺序在此之后，因此光标位置保持一致。
        # 整段 mutate 在锁内一次完成，避免跨线程读取者看到删行/光标移动的中间态。
        cx = screen.cursor.x
        with self._screen_lock:
            saved_margins = screen.margins
            screen.margins = None  # 临时取消滚动区域限制，确保对整屏生效
            screen.cursor.y = 0
            screen.cursor.x = 0
            try:
                screen.delete_lines(k)
            finally:
                screen.margins = saved_margins
            screen.cursor.y = cy - k
            screen.cursor.x = cx
            screen.dirty.update(range(lines))

    def _update_pty_size(self):
        self._pty_retry_timer.stop()
        self._pty_retries = 0
        self._retry_pty_size()

    def _retry_pty_size(self):
        # Only the settled grid is authoritative. A later reflow starts
        # its own retry budget, and closing a session cancels pending work.
        if self._backend is None or self._cleaned_up or self._reflow_inflight:
            return
        try:
            if self._backend.resize(self.term_cols, self.term_rows) is not False:
                return
        except Exception as exc:
            logger.warning("[Terminal] Error updating PTY size: %s", exc)
        delays = (100, 300, 900)
        if self._pty_retries < len(delays):
            self._pty_retry_timer.start(delays[self._pty_retries])
            self._pty_retries += 1

    def _write_to_backend(self, data: bytes, *, terminal_reply=False) -> bool:
        """写入数据到终端后端"""
        recovery = getattr(self, "_ssh_recovery", None)
        if recovery is not None and recovery.block_input:
            return False
        if self._backend is None or not getattr(self._backend, 'is_running', True):
            return False
        targets, edit = (), None
        if (self._paste_thumbnails
                and (data in (b'\x15', b'\x0b')
                     or (data.startswith((b'\x7f', b'\x17')) and not data.strip(data[:1]))
                     or (data.startswith(b'\x1b[3~') and not data.replace(b'\x1b[3~', b'')))
                and self._screen_lock.acquire(blocking=False)):
            try:
                from terminal_graphics import paste_delete_targets
                targets, edit = paste_delete_targets(
                    self.screen, self._paste_thumbnails, data, self._paste_edit)
            finally:
                self._screen_lock.release()
        try:
            ok = self._backend.write(data)
        except Exception:
            logger.warning("_write_to_backend: write failed", exc_info=True)
            return False
        if ok and not terminal_reply:
            local_input(self, data)
        # 用户提交了命令（回车/换行）→ 此后第一次输出停顿才视为"执行完毕"。
        # 自动应答（设备属性、光标位置上报等）不含换行，不会误触发；
        # 这样 claude code 等 TUI 闲置时的周期性重绘不会再点亮导航绿点。
        if ok and self._paste_thumbnails:
            self._paste_edit = edit
            for entry in targets:
                entry.deleting = True
        # Shift+Enter inserts a newline. Ctrl+U may only clear one line.
        if ok and self._paste_thumbnails and data in (b'\r', b'\x03'):
            self._paste_thumbnails.clear()
        if ok and (b'\r' in data or b'\n' in data):
            self._shell_initializing_until = 0
            self._pending_user_command = True
            self._shell_command_state = None
        return ok

    def _forward_process_input(self, data: str):
        """screen 的 DSR/DA 应答出口（在 feed 线程、持 _screen_lock 时被调）。

        _write_to_backend 只写 pty/ssh 通道，不碰 _screen_lock，不会自锁。
        """
        self._write_to_backend(data.encode(), terminal_reply=True)

    def resizeEvent(self, event: QResizeEvent):
        """窗口大小变化 - 使用防抖机制避免频繁重绘导致闪烁"""
        super().resizeEvent(event)
        if self._ssh_recovery is not None:
            self._ssh_recovery.reposition()

        # 重新定位搜索栏（这个可以立即执行，很轻量）
        if hasattr(self, '_search_bar') and self._search_bar:
            self._position_search_bar()

        # 重新定位右缘滚动条（覆盖式子控件，轻量）
        self._position_scrollbar()

        # 重新定位 scrollback 指示点
        if self._scrollback_dot_btn is not None and self._scrollback_dot_btn.isVisible():
            self._position_scrollback_dot()

        # 重新定位分屏标题栏
        if self._header_bar is not None and self._header_h:
            self._position_header_bar()

        # 记录当前大小
        self._last_resize_size = self.size()
        self._schedule_grid_resize()

        # 立即触发一次轻量级重绘（只是缩放旧缓存，不重建）
        self.update()

    def _sync_layout_size(self):
        # Reparenting a live pane can show it and change its header while
        # the new splitter still has its temporary geometry. Sending both
        # sizes lets two shell redraws arrive against the same final grid.
        if self._backend is None:
            self._update_terminal_size()
        else:
            self._schedule_grid_resize()

    def _schedule_grid_resize(self):
        self._resize_pending = True
        self._resize_timer.start(150)

    def _do_resize_update(self):
        """防抖后真正执行 resize 更新"""
        if not self._resize_pending:
            return

        self._resize_pending = False
        self._update_terminal_size()

    def set_fast_resize(self, on: bool):
        """开启/关闭「快速 resize」模式。

        开启时 paintEvent 不再每帧重建整屏，而是把上一帧的缓存缩放贴到当前尺寸
        （便宜很多），用于弹簧/动画等连续 resize 场景。退出时立即处理待定的尺寸
        更新，按最终网格重绘；大历史仍可交给后台 reflow。
        """
        on = bool(on)
        if on == self._fast_resize:
            return
        self._fast_resize = on
        if not on:
            # The final geometry is known. Reflow before repainting so we do not
            # render the old grid once more and wait for the drag debounce.
            if self._resize_pending:
                self.flush_resize()
            self.update()

    def flush_resize(self):
        """立即处理待定的 resize，跳过防抖定时器。

        注意：大历史时网格重算内部仍可能转入后台线程（异步 reflow），
        本方法只保证"立刻开始"，不保证返回时 screen 已收敛。"""
        self._resize_timer.stop()
        if self._resize_pending:
            self._resize_pending = False
            self._update_terminal_size()

    def set_working_dir(self, path: str):
        """设置工作目录（用于自动启动终端时）"""
        self._working_dir = path

    def start_process(self, command: List[str], cwd: Optional[str] = None, preset_commands=(),
                      quick_commands=(), quick_batches=(), on_preset_delivered=None, *, ssh_recovery=None, managed=None):
        """启动子进程

        Args:
            command: 要执行的命令
            cwd: 工作目录，如果为None则使用当前进程的工作目录
        """
        if self._cleaned_up:
            return
        if self._ssh_recovery is not None and self._ssh_recovery is not ssh_recovery:
            return
        if self._backend is not None:
            if self._backend.is_running:
                return
            # 已退出的旧后端：先 stop() 释放 master fd 与信号桥，否则每次
            # "退出 → 再启动"都泄漏一个 fd（旧实例从未被清理）
            self.stop_process(keep_recovery=ssh_recovery is not None)

        self._ssh_recovery = ssh_recovery
        self._managed_options = managed
        self.attention_reset.emit()
        self._startup_input.clear()
        self._retryable_quick_commands.clear()
        self._failed_process_start = None
        self._preset_delivery = on_preset_delivered
        request = (list(command), cwd or os.getcwd(), tuple(preset_commands))
        self._preset_pending = bool(request[2])
        self._process_start_token = request
        self._pending_process_start = request
        if quick_commands:
            self._queue_startup_commands(quick_commands)
        for batch, callback in quick_batches:
            self._queue_startup_commands(batch, callback)
        self._sync_process_input()
        self.process_start_changed.emit()
        self._try_start_process(request)

    def _try_start_process(self, request):
        """等 reflow 释放屏幕后启动；重试不阻塞 GUI，并可被关闭/新请求作废。"""
        if self._cleaned_up or self._pending_process_start is not request:
            return
        if not self._screen_lock.acquire(blocking=False):
            QTimer.singleShot(20, lambda: self._try_start_process(request))
            return
        try:
            self._reset_process_screen()
        finally:
            self._screen_lock.release()
        command, cwd, _ = request
        self._utf8_decoder.reset()
        self._output_cancelled = threading.Event()
        self._sequence_buffer = TerminalSequenceBuffer()
        self._shell_command_state = None
        # 更新终端大小
        self._update_terminal_size()

        # 创建后端
        try:
            if self._managed_options is not None:
                from session_host import ManagedBackend
                self._backend = ManagedBackend(**self._managed_options)
            else:
                self._backend = create_backend()
                if getattr(self._backend, 'ordinary', False) is True:
                    self._backend.title = os.path.basename(command[0])
                    self._managed_options = dict(ordinary=True, title=self._backend.title)
            self._phone_input = None
        except OSError as exc:
            self._report_start_failure(request, str(exc))
            return

        # 断开旧信号桥的连接（防止信号泄漏）
        if hasattr(self, '_signal_bridge') and self._signal_bridge:
            try:
                self._signal_bridge.output_received.disconnect()
                self._signal_bridge.process_finished.disconnect()
            except (TypeError, RuntimeError):
                pass  # 信号可能已断开

        # 创建信号桥（用于线程安全的 Qt 信号发射）
        self._signal_bridge = TerminalSignalBridge()
        self._signal_bridge.output_received.connect(self._on_output)
        self._signal_bridge.process_finished.connect(self._on_process_finished)
        backend = self._backend
        bridge = self._signal_bridge
        ssh_recovery = self._ssh_recovery

        # 设置后端回调（在后端读取线程上调用）
        def on_output(data: bytes):
            if self._signal_bridge is not bridge or self._cleaned_up:
                return
            self.output_bytes += len(data)
            if ssh_recovery is not None:
                ssh_recovery.observe(data, request)
            if TerminalWidget.PARSE_ON_READER_THREAD:
                # 直接在读取线程解析：pyte feed 不再占用 GUI 线程。screen 读写由
                # _screen_lock 互斥，QTimer 类操作经 _output_activity 信号回 GUI。
                self._on_output(data)
            else:
                # 原行为：marshal 到 GUI 线程解析。
                bridge.output_received.emit(data)

        def on_exit(status: int):
            if self._signal_bridge is bridge and not self._cleaned_up:
                bridge.process_finished.emit(status)

        self._backend.on_output = on_output
        self._backend.on_exit = on_exit

        if self._managed_options is not None:
            from session_ui import start_async
            start_async(self, backend, request)
            return
        if getattr(type(backend), "begin_start", None) is not None:
            fd = backend.begin_start(command, cwd, self.term_cols, self.term_rows)
            if fd is None:
                self._finish_process_start(request, False)
                return
            notifier = QSocketNotifier(fd, QSocketNotifier.Type.Read, self)
            self._exec_notifier = notifier

            def exec_ready():
                if self._pending_process_start is not request:
                    return
                # finish_start closes the descriptor on both success and failure.
                notifier.setEnabled(False)
                started = backend.finish_start(blocking=False)
                if started is None:
                    notifier.setEnabled(True)
                    return
                self._clear_exec_notifier()
                self._finish_process_start(request, started)

            notifier.activated.connect(exec_ready)
        else:
            started = backend.start(command, cwd, self.term_cols, self.term_rows)
            self._finish_process_start(request, started)

    def _clear_exec_notifier(self):
        if self._exec_notifier is not None:
            self._exec_notifier.setEnabled(False)
            self._exec_notifier.deleteLater()
            self._exec_notifier = None

    def _finish_process_start(self, request, started):
        self._pending_process_start = None
        if started:
            self._shell_initializing_until = time.monotonic() + 1.0
            self._has_started_process = True
            self._sync_process_input()
            from mobile_terminal import terminal_started
            terminal_started(self)
            preset_commands = request[2]
            delivered, self._preset_delivery = self._preset_delivery, None
            queued, self._startup_input = self._startup_input, []
            self._retryable_quick_commands.clear()
            self.process_start_changed.emit()
            if self._process_start_token is not request:
                return
            if preset_commands:
                self._send_preset_commands(preset_commands, delivered)
            elif delivered is not None:
                delivered()
            # 延迟再次更新终端大小（确保窗口布局完成）
            QTimer.singleShot(100, self._update_terminal_size)
            QTimer.singleShot(500, self._update_terminal_size)
            for deliver in queued:
                if self._process_start_token is not request or not self.is_running():
                    break
                deliver()
        else:
            reason = getattr(self._backend, "start_error", "") or t("terminal.backend_start_failed")
            self._report_start_failure(request, reason)

    def _send_preset_commands(self, commands, on_delivered=None):
        """向指定终端发送命令（使用闭包绑定终端引用）"""
        commands = list(commands)
        session_token = self._process_start_token

        def send_next():
            if not commands or self._process_start_token is not session_token:
                return
            if self.is_starting():
                QTimer.singleShot(50, send_next)
                return
            if not self.is_running():
                return
            if self._defer_native_paste_input(send_next):
                return
            cmd = commands.pop(0)
            accepted = self._send_text_now(cmd + '\r')
            if self._process_start_token is not session_token:
                return
            if accepted and commands:
                QTimer.singleShot(300, send_next)
            else:
                self._preset_pending = False
                if accepted and on_delivered is not None:
                    on_delivered()

        # 延迟 500ms 等待 shell 初始化
        QTimer.singleShot(500, send_next)

    def _report_start_failure(self, request, reason):
        retry_commands = tuple(self._retryable_quick_commands)
        delivered = self._preset_delivery
        recovery = self._ssh_recovery
        self.stop_process(keep_recovery=recovery is not None)
        if recovery is not None:
            self._pending_ssh_password = None
            recovery.finished(255)
        else:
            self._failed_process_start = (*request, (), retry_commands, delivered)
        detail = "".join(ch if ch.isprintable() else " " for ch in reason)
        message = (f"{t('status.start_failed')}: {detail}" if recovery is not None
                   else t("terminal.start_failure_retry", reason=detail))
        with self._screen_lock:
            self.stream.feed("\r\n" + message + "\r\n")
        self._invalidate_render_cache()
        self.update()
        self.process_start_changed.emit()

    def _reset_process_screen(self):
        """新进程使用默认协议状态，保留前一个会话的主屏内容和历史。"""
        self._alert_tail = ''
        self._pending_alert_word = None
        self._alert_repaint = None
        self._alert_muted_until = 0.0
        previous = self.screen
        if previous._in_alt_screen:
            previous.reset_mode(1049, private=True)
        screen = CompatibleHistoryScreen(previous.columns, previous.lines,
                                         history=previous.history.size)
        screen.set_mode(pyte.modes.LNM)
        # Transfer rows only. The old defaultdict factory captures its screen
        # and would keep using that process's reverse-video mode for new rows.
        screen.buffer.update(previous.buffer)
        screen.history = previous.history
        screen._total_history_lines = previous._total_history_lines
        screen.cursor.x = min(previous.cursor.x, screen.columns - 1)
        screen.cursor.y = min(previous.cursor.y, screen.lines - 1)
        screen.process_input_writer = self._forward_process_input
        self.screen = screen
        self.stream = pyte.Stream(screen)
        self.stream.use_utf8 = False
        self._tracked_mode_gen_seen = screen._tracked_mode_gen
        self._mouse_mode = self._mouse_mode_click = self._focus_report_mode = False
        self._reset_input_line()
        self._history_count_cached = self._history_count_locked()
        self._clear_selection()
        self._invalidate_render_cache()

    def _on_output(self, data: bytes):
        """处理输出数据（读取线程或 GUI 线程，取决于 PARSE_ON_READER_THREAD）"""
        if self._cleaned_up or self._output_cancelled.is_set():
            return
        try:
            text = self._utf8_decoder.decode(data)
            self._process_output_text(text)
        except Exception as e:
            logger.exception(f"Output error: {e}")

    def _osc_color_reply(self, code: str, terminator: str) -> bytes:
        """OSC 10/11/12 查询的应答：\x1b]<code>;rgb:rrrr/gggg/bbbb<ST>。

        用 xterm 的 16 位分量格式（每分量 = 8 位值 ×257），终止符沿用查询
        的写法（BEL / ST），与 xterm、iTerm2、kitty 的行为一致。
        """
        color = {'10': self.fg_color, '11': self.bg_color,
                 '12': self._cursor_color}.get(code, self.bg_color)
        rgb = 'rgb:%04x/%04x/%04x' % (
            color.red() * 257, color.green() * 257, color.blue() * 257)
        return f'\x1b]{code};{rgb}{terminator}'.encode('ascii')

    def _process_output_text(self, text: str):
        """过滤终端查询/噪声序列并 feed 进 pyte。

        DSR（\x1b[6n / \x1b[5n）、DA（\x1b[c）、鼠标/焦点上报模式（?1000-1006 /
        ?1004）都交给 pyte 解析后走 CompatibleHistoryScreen 的钩子：解析器是
        增量状态机，序列被读取块边界拆开也能拼上；DSR 在流内原位作答，天然
        按查询点**之前**已上屏的内容给光标位置。以前在块内找子串既漏跨块又要
        手工切块递归。
        """
        cancelled = self._output_cancelled
        if self._cleaned_up or cancelled.is_set():
            return
        # ssh 密码提示一次性自动回填（Remote 面板里已输入过该主机密码）
        if getattr(self, '_pending_ssh_password', None):
            if self._ssh_recovery is not None and self._ssh_recovery.connected:
                self._pending_ssh_password = None
            else:
                self._maybe_autofill_password(text)

        # 发送原始输出信号（只有启用 API 服务器时才发射）
        if self._api_output_enabled:
            self.raw_output_received.emit(text)

        # 诊断捕获：记录过滤前的原始文本
        if self._debug_capture_enabled and self._debug_capture_file:
            from datetime import datetime
            ts = datetime.now().strftime('%H:%M:%S.%f')[:12]
            self._debug_capture_file.write(f"\n{'='*60}\n")
            self._debug_capture_file.write(f"[{ts}] RAW ({len(text)} chars):\n")
            self._debug_capture_file.write(repr(text) + '\n')

        text = self._sequence_buffer.feed(text)

        # 没有 ESC 的纯文本块（大多数输出）直接跳过下面十几趟正则全扫
        if '\x1b' in text:
            # 响应 Secondary DA 查询 (\x1b[>c 或 \x1b[>0c)
            # Claude Code / Ink 用此检测终端类型和版本来决定渲染模式。
            # 不回复会导致超时→回退到精简布局（无 box-drawing 边框）。
            # （pyte 会忽略 '>' 把它当主 DA，无法在钩子里区分，仍用子串扫描）
            if self._RE_DA2_QUERY.search(text):
                # 回复为 VT520 兼容 (65), 版本 100
                self._write_to_backend(b'\x1b[>65;100;0c', terminal_reply=True)

            # 响应 XTVERSION 查询 (\x1b[>q 或 \x1b[>0q)
            # XTVERSION 标准允许省略参数（默认 0），codex 用的 ratatui/crossterm
            # 走的就是裸 \x1b[>q 形式。Pp 任意数字都视为 XTVERSION 请求。
            # 不回复 → 上层 TUI 超时 → 降级渲染（box-drawing 边框丢失等症状）
            if self._RE_XTVERSION_QUERY.search(text):
                self._write_to_backend(b'\x1bP>|SmartTerminal(1.0)\x1b\\', terminal_reply=True)

            # 响应 OSC 10/11/12 前景/背景/光标色查询：不回复时 Claude Code 等
            # 会默认按深色终端渲染，浅色主题下用户消息成了一条条黑底高亮块。
            # 查询本身随后被 _RE_OSC_OTHER 剥掉，不进 pyte。
            for _m in self._RE_OSC_COLOR_QUERY.finditer(text):
                self._write_to_backend(self._osc_color_reply(_m.group(1), _m.group(2)), terminal_reply=True)

            # 只过滤pyte完全不支持且会导致问题的序列（使用预编译正则）
            text = self._RE_SYNC_OUTPUT.sub('', text)      # Sync output (不支持)
            text = self._RE_KITTY_KEYBOARD.sub('', text)   # Kitty keyboard protocol
            text = self._RE_TERMINAL_QUERY.sub('', text)   # 终端查询响应（已回复，过滤掉不传给pyte）
            text = self._RE_CURSOR_STYLE.sub('', text)     # 光标样式

            # A quiet stream is not proof of completion. Use explicit shell
            # integration markers; never treat their text as a command.
            if '\x1b]133;' in text:
                for marker in self._RE_COMMAND_MARK.finditer(text):
                    status = (marker[2] or "").split(";", 1)[0]
                    if marker[1] == "C":
                        self._shell_command_state = "running"
                    elif status.isdecimal():
                        self._shell_command_state = "done" if not status.strip("0") else "failed"
                    else:
                        self._shell_command_state = "ended"

            # OSC序列（使用预编译正则）
            text = self._RE_OSC_TITLE.sub('', text)         # OSC 0,1,2 标题
            text = self._RE_OSC_OTHER.sub('', text)         # 其他 OSC 序列 (7, 133 等)

        if '\x1b' in text:
            # pyte 不支持的字符串序列（内容会泄漏到显示缓冲区）
            text = self._RE_DCS.sub('', text)               # DCS 设备控制字符串
            text = self._RE_APC.sub('', text)               # APC 应用程序命令
            text = self._RE_PM.sub('', text)                # PM 隐私消息

        # 仅过滤纯噪声：UTF-8 解码失败产生的替换字符（不是程序真正输出的内容）
        # 注意：不要过滤可显示的 Unicode 符号（如 ⏺ U+23FA），否则 codex /
        # claude code 这类用 BMP 符号做行首/状态标记的工具会丢失关键信息。
        if '\uFFFD' in text:
            text = text.replace('\uFFFD', '')  # � (替换字符)

        # Apply links and images at their original cursor positions. Only text
        # reaches pyte, output alerts and the session recording.
        parts = (self._RE_OUTPUT_EVENT.split(text)
                 if '\x1b]8;' in text or '\x1b_G' in text else [text])
        if len(parts) > 1:
            text = ''.join(parts[::3])
        # 此时 OSC 的 BEL 终止符已剥掉，只把真正响铃当成需要交互。
        if '\x07' in text:
            self.interaction_requested.emit()

        # 输出规则提醒：命中 Traceback/FAILED 等模式 → 标签红点+导航提醒
        if text and self.ALERT_RULES_ENABLED and self._ALERT_COMPILED:
            try:
                self._scan_output_alerts(text)
            except Exception:
                logger.debug("_scan_output_alerts: suppressed exception", exc_info=True)

        # 诊断捕获：记录过滤后的文本
        if self._debug_capture_enabled and self._debug_capture_file:
            self._debug_capture_file.write(f"FILTERED ({len(text)} chars):\n")
            self._debug_capture_file.write(repr(text) + '\n')
            self._debug_capture_file.flush()

        # feed 及其直接依赖的历史行数读取在锁内完成，保证与跨线程读取者
        # （openai_server worker、GUI 线程 paintEvent/选区）互斥，不会读到
        # mutate 到一半的屏幕。大块按 _FEED_SLICE_CHARS 分片、片间释放锁，
        # GUI 线程最多等一片（~15ms）而不是整块（256KB 要 200~300ms）。
        # pyte Stream 是增量状态机，ESC 序列切在片中间也能续接。
        # lines_added 按片累加：每片在自己的持锁区间内取差值，异步 reflow 若
        # 插在片间修正了 _total_history_lines 不会被算进来——与整块原子时
        # "只计本次 feed 新增"的语义一致。
        lines_added = 0
        new_text = False
        screen = self.screen
        lock = self._screen_lock
        batches = self._output_batches(parts)
        current = next(batches, None)
        while current is not None:
            if cancelled.is_set():
                return
            # 关闭时读取线程可能正等后台 reflow 的锁。可取消的等待避免
            # GUI 在 backend.stop().join() 上为每个终端再停顿两秒。
            if not lock.acquire(timeout=.02):
                continue
            try:
                if cancelled.is_set():
                    return
                old_total = screen._total_history_lines
                render_dirty = screen.dirty
                screen.dirty = set()
                screen._drew_text = False
                try:
                    for kind, piece in current:
                        if kind == 'link':
                            screen.hyperlink = piece
                        elif kind == 'graphics':
                            screen.graphics.handle(piece, screen.cursor.x, screen.cursor.y)
                        else:
                            self._feed_locked(piece)
                    new_text |= screen.consume_text_activity(
                        screen.dirty, screen._total_history_lines > old_total)
                finally:
                    render_dirty.update(screen.dirty)
                    screen.dirty = render_dirty
                lines_added += screen._total_history_lines - old_total
                current = next(batches, None)
                if current is None:
                    # 顺手刷新显示用的历史行数缓存（len() 一次，几乎免费）
                    self._history_count_cached = self._history_count_locked()
            finally:
                lock.release()
            if current is None:
                break
            # 片间真让出：RLock 不公平，释放后立刻重进锁，GUI 线程即使已在等
            # 也抢不到（macOS 上 sleep(0) 不换线程），短睡才能把锁让出去
            cancelled.wait(self._FEED_SLICE_YIELD_S)

        # 鼠标/焦点上报模式：screen 钩子里追踪，按代数同步到 widget 属性
        # （读取线程写、GUI 线程读，都是简单赋值；不清零测试/外部直接设的值）
        gen = screen._tracked_mode_gen
        if gen != self._tracked_mode_gen_seen:
            self._tracked_mode_gen_seen = gen
            self._mouse_mode = screen._mouse_mode
            self._focus_report_mode = screen._focus_report

        # 滚动位置稳定化：用户回滚浏览时新输出不应让显示内容跳动。补偿逻辑
        # 改 scroll_offset，而 scroll_offset 由 GUI 线程独占读写——读取线程
        # 经信号 marshal 回 GUI 执行（同线程直连、跨线程排队），避免并发改。
        # At the bottom only active search results need eviction updates.
        if lines_added > 0 and (self.scroll_offset > 0 or self._search_matches):
            self._history_grew.emit(lines_added)

        # 标记内容已变化，让定时器统一处理重绘（避免高频输出时的重绘风暴）
        self._content_dirty = True

        # 缓冲输出，由定时器统一发送（避免高频输出时的信号风暴）
        self._buffer_output(text)

        # 记录输出活动并重置空闲计时器：停顿超过阈值即视为本轮执行完毕。
        # _activity_idle_timer 是 QTimer，只能在 GUI 线程操作；当本方法跑在读取
        # 线程时(PARSE_ON_READER_THREAD)，经 _output_activity 信号 marshal 回 GUI。
        # 同线程发射时是直连(等价于原地调用)，无额外延迟。
        if text:
            self._output_activity.emit(len(text) if new_text else 0, cancelled)
        elif len(parts) > 1:
            # A graphics-only packet also needs a frame.
            self._refresh_requested.emit()

    def _output_batches(self, parts):
        """每批按原顺序应用链接和文本，限制持锁期间处理的字符及链接数。"""
        step = self._FEED_SLICE_CHARS
        batch = []
        remaining = step
        for index in range(0, len(parts), 3):
            if index:
                link, graphics = parts[index - 2:index]
                batch.append(('link', link) if graphics is None else ('graphics', graphics))
                remaining -= 1
            chunk = parts[index]
            start = 0
            while len(chunk) - start >= remaining:
                if remaining:
                    batch.append((None, chunk[start:start + remaining]))
                    start += remaining
                yield batch
                batch = []
                remaining = step
            if start < len(chunk):
                batch.append((None, chunk[start:]))
                remaining -= len(chunk) - start
        if batch:
            yield batch

    def _feed_locked(self, text: str):
        """把一片文本送入 pyte（调用方须持 _screen_lock），带逐字符错误恢复。"""
        try:
            text = self.screen.repair_readline_sgr(text)
            self.stream.feed(text)
        except Exception as feed_err:
            # pyte 处理异常时尝试逐字符恢复，避免丢失整块数据
            logger.warning(f"[Terminal] stream.feed error: {feed_err}, attempting char-by-char recovery")
            if self._debug_capture_enabled and self._debug_capture_file:
                self._debug_capture_file.write(f"FEED ERROR: {feed_err}\n")
            for ch in text:
                try:
                    self.stream.feed(ch)
                except Exception:
                    logger.debug("_on_output: suppressed exception", exc_info=True)

    def _on_output_activity(self, n: int, source=None):
        """GUI 线程：标记有输出活动并重置“执行完毕”空闲计时器。"""
        if self._cleaned_up:
            return
        self._output_revision += 1
        pending = self._pending_alert_word
        if pending is not None:
            # 解析可能在读取线程，定时器只在 GUI 线程启动。
            QTimer.singleShot(100, lambda: self._finish_alert_word(pending))
        if (self._search_pending_text and self._search_bar and not self._search_bar.isHidden()
                and not self._search_refresh_timer.isActive()):
            self._search_refresh_timer.start(450)
        self._schedule_refresh()
        if not self._output_buffer_timer.isActive():
            self._output_buffer_timer.start()
        if (not n or self._output_cancelled.is_set()
                or (source is not None and source is not self._output_cancelled)
                or (self._backend is not None and not getattr(self._backend, 'is_running', True))):
            return
        self._activity_deadline_ns = time.monotonic_ns() + self._ACTIVITY_IDLE_MS * 1_000_000
        if not self._had_output_activity:
            self._had_output_activity = True
            self.output_active_changed.emit(True)
        self._activity_bytes += n
        # The timeout checks the latest deadline. Avoid unregistering and
        # registering the same Qt timer on every packet of a busy stream.
        if not self._activity_idle_timer.isActive():
            self._activity_idle_timer.start(self._ACTIVITY_IDLE_MS)

    def _on_history_grew(self, lines_added: int):
        """GUI 线程：读取线程 feed 新增历史行后，补偿回滚浏览位置。

        仅在用户回滚浏览（scroll_offset>0）时把 scroll_offset 上移等量行数，
        保持 display_start 不变、可见内容不跳动。scroll_offset 全程 GUI 独占。
        """
        if self._search_matches:
            self._shift_search_results()
        if lines_added <= 0 or self.scroll_offset <= 0:
            return
        max_scroll = self._get_history_count()
        self.scroll_offset = min(self.scroll_offset + lines_added, max_scroll)

    def toggle_debug_capture(self):
        """切换原始输出诊断捕获（用于排查内容过滤问题）"""
        if self._debug_capture_enabled:
            # 关闭捕获
            self._debug_capture_enabled = False
            if self._debug_capture_file:
                self._debug_capture_file.close()
                self._debug_capture_file = None
            logger.info("[Terminal] Debug capture DISABLED")
        else:
            # 开启捕获
            capture_path = str(get_data_dir() / 'terminal_raw_capture.log')
            self._debug_capture_file = open(capture_path, 'w', encoding='utf-8')
            self._debug_capture_enabled = True
            logger.info(f"[Terminal] Debug capture ENABLED → {capture_path}")

    _INTERACTION_MARKERS = INTERACTION_MARKERS

    def _detect_interaction_prompt(self):
        """检测可见屏幕底部是否有等待用户操作的交互提示。

        返回匹配行拼接成的签名字符串（供调用方去重），没有提示则返回 None。
        """
        try:
            with self._screen_lock:
                screen = self.screen
                lines = []
                for y in range(max(0, screen.lines - 15), screen.lines):
                    row = screen.buffer.get(y)
                    if row:
                        # Wide-character continuation cells have empty data.
                        lines.append(''.join(row[x].data for x in range(screen.columns)))
        except Exception:
            logger.debug("_detect_interaction_prompt: snapshot failed", exc_info=True)
            return None
        matched = []
        for line in lines:
            lower = line.lower()
            if any(marker in lower for marker in self._INTERACTION_MARKERS):
                matched.append(line.strip())
        if not matched:
            return None
        return '\n'.join(matched)

    def _check_activity_deadline(self):
        """A timer wakeup alone does not establish that output has stopped."""
        if self._cleaned_up or not self._had_output_activity:
            return
        remaining = self._activity_deadline_ns - time.monotonic_ns()
        if remaining > 0:
            self._activity_idle_timer.start((remaining + 999_999) // 1_000_000)
            return
        self._on_activity_settled()

    def _end_output_activity(self):
        self._activity_deadline_ns = 0
        self._activity_bytes = 0
        if self._had_output_activity:
            self._had_output_activity = False
            self.output_active_changed.emit(False)

    def _on_activity_settled(self):
        """输出停顿超过阈值：疑似本轮命令/Claude 执行完毕 → 请求导航提醒。

        若屏幕上出现等待操作的交互提示（确认框 / y/n 询问），发
        interaction_requested——该信号即使在活动终端也会点亮导航橙点，且不依赖
        _pending_user_command（Claude 跑到一半弹确认框时并没有新的用户回车）。
        否则按"执行完毕"处理：是否真正打标由 MainWindow 决定（正在看的活动
        终端不打扰）。只在确有一定量输出后才上报，过滤掉纯按键回显这类微小活动。
        """
        if self._cleaned_up or not self._had_output_activity:
            return
        substantial = self._activity_bytes >= 4
        if substantial:
            if not self._screen_lock.acquire(blocking=False):
                # reflow/解析还在运行：保留活动计数和待通知命令，稍后再判定。
                self._activity_idle_timer.start(50)
                return
            try:
                sig = self._detect_interaction_prompt()
            finally:
                self._screen_lock.release()
        self._end_output_activity()
        if not substantial:
            return
        if sig is not None:
            if sig != self._last_interaction_sig:
                self._last_interaction_sig = sig
                self._pending_user_command = False
                self.interaction_requested.emit()
            return
        self._last_interaction_sig = None
        if self._pending_user_command:
            self._pending_user_command = False
            self.attention_requested.emit()

    def _on_process_finished(self, status: int):
        """进程结束"""
        if self._cleaned_up:
            return
        sender = self.sender()
        if isinstance(sender, TerminalSignalBridge) and sender is not self._signal_bridge:
            return
        self._finish_alert_word(self._pending_alert_word)
        self._cancel_clipboard_probes()
        self._paste_thumbnails.clear()
        self._pty_retry_timer.stop()
        self._activity_idle_timer.stop()
        self._end_output_activity()
        self._pending_user_command = False
        self._pending_ssh_password = None
        # 已退出的标签页仍保留屏幕供查看，但不能继续占用输入线程和 PTY。
        # 保留后端对象，使 has_started() 不把历史标签页当作未使用的空终端。
        backend = self._backend
        if backend is not None and not getattr(backend, 'is_running', True):
            backend.stop()
        # 程序被杀/崩溃时来不及发 \x1b[?1004l：这里复位，下一个 shell 的点击定位才正常
        # （screen 侧同步复位、不改代数：下次真的收到 ?1004h 才会再同步成 True）
        self._focus_report_mode = False
        self.screen._focus_report = False
        self._sync_process_input()
        if self._ssh_recovery is None or not self._ssh_recovery.finished(status):
            self.session_ended.emit()
        # 关闭诊断捕获文件
        if self._debug_capture_file:
            self._debug_capture_file.close()
            self._debug_capture_file = None

    def _buffer_output(self, text: str):
        if not text:
            return
        limit = self._OUTPUT_BUFFER_MAX_CHARS
        with self._output_buffer_lock:
            if len(text) > limit:
                text = text[-limit:]
                self._output_buffer_truncated = True
            self._output_buffer.append(text)
            self._output_buffer_chars += len(text)
            excess = self._output_buffer_chars - limit
            while excess > 0:
                oldest = self._output_buffer.popleft()
                removed = min(excess, len(oldest))
                if removed < len(oldest):
                    self._output_buffer.appendleft(oldest[removed:])
                self._output_buffer_chars -= removed
                excess -= removed
                self._output_buffer_truncated = True

    def _flush_output_buffer(self):
        """Swap bounded recording chunks under lock, then emit on the GUI thread."""
        with self._output_buffer_lock:
            if not self._output_buffer:
                return
            buf = self._output_buffer
            truncated = self._output_buffer_truncated
            self._output_buffer = deque()
            self._output_buffer_chars = 0
            self._output_buffer_truncated = False
        recorded = ''.join(buf)
        if truncated:
            recorded = t('terminal.recording_truncated') + '\n' + recorded
        self.output_recorded.emit(recorded)

    def _debug_save_cache_pixmap(self):
        """保存当前 cache pixmap 为 PNG，便于和屏幕实际显示对比。"""
        if self._cache_pixmap is None or self._cache_pixmap.isNull():
            return None
        out_path = str(get_data_dir() / 'pyte_cache_dump.png')
        ok = self._cache_pixmap.save(out_path, "PNG")
        if ok:
            return out_path
        return None

    def _debug_save_widget_screenshot(self):
        """抓取 widget 当前实际显示（包括 paintEvent 所有 overlay 之后），保存 PNG。

        这个 PNG 应该和你眼睛在 Stellar 窗口看到的内容一致；和 cache pixmap PNG 对比
        就能定位 bug 是在缓存阶段还是 paintEvent 的 overlay 阶段（cursor / selection /
        search highlight / IME preedit）。
        """
        out_path = str(get_data_dir() / 'pyte_widget_screenshot.png')
        pix = self.grab()
        if pix.isNull():
            return None
        ok = pix.save(out_path, "PNG")
        if ok:
            return out_path
        return None

    def _debug_dump_buffer(self):
        """调试：将 pyte 缓冲区内容导出到文件。

        为了诊断 CJK 渲染问题，包含两类信息：
        1) 行预览（直接 join，空 data 用 '·' 表示便于看 stub）
        2) 含 CJK 的行：逐 cell 详细输出（col / repr(data) / east_asian_width）
        3) Stellar 进程内实测字体度量（QFontInfo / QFontMetricsF / painter.fontMetrics()）
           —— 这是诊断 char_width 与 CJK glyph advance 不匹配的关键。
        """
        dump_path = str(get_data_dir() / 'pyte_buffer_dump.txt')

        # --- 进程内实测字体度量 ---
        from PyQt6.QtGui import QFontInfo, QFontMetricsF, QPixmap, QPainter
        finfo = QFontInfo(self.term_font)
        fmf = QFontMetricsF(self.term_font)
        # painter 视角度量（与 _rebuild_cache 时上下文一致）
        _pix = QPixmap(max(1, int(self.width())), max(1, int(self.height())))
        _p = QPainter(_pix)
        _p.setFont(self.term_font)
        pfm = _p.fontMetrics()

        font_metrics_lines = []
        font_metrics_lines.append(f"font requested: Monaco 12, actual family={finfo.family()!r}, "
                                  f"px={finfo.pixelSize()}, pt={finfo.pointSize()}, "
                                  f"fixedPitch={finfo.fixedPitch()}")
        font_metrics_lines.append(f"self.char_width = {self.char_width}")
        font_metrics_lines.append(f"QFontMetricsF: 'W'={fmf.horizontalAdvance('W'):.4f}, "
                                  f"'你'={fmf.horizontalAdvance('你'):.4f}, "
                                  f"'好'={fmf.horizontalAdvance('好'):.4f}")
        font_metrics_lines.append(f"painter.fontMetrics() (int): 'W'={pfm.horizontalAdvance('W')}, "
                                  f"'你'={pfm.horizontalAdvance('你')}, "
                                  f"'好'={pfm.horizontalAdvance('好')}, "
                                  f"'呀'={pfm.horizontalAdvance('呀')}")
        cjk_adv = pfm.horizontalAdvance('你')
        alloc = 2 * self.char_width
        font_metrics_lines.append(f"==> 2*char_width = {alloc:.4f}, painter CJK advance = {cjk_adv}, "
                                  f"差额 = {alloc - cjk_adv:+.4f} px "
                                  f"({'cell 比 glyph 宽（正常）' if alloc >= cjk_adv else 'CJK 溢出 cell（异常 → 被后字覆盖）'})")
        _p.end()

        def _row_has_cjk(row_obj, cols):
            for c in range(cols):
                try:
                    ch = row_obj[c]
                    t = ch.data if hasattr(ch, 'data') else str(ch)
                except (KeyError, IndexError, TypeError):
                    continue
                if t and unicodedata.east_asian_width(t[0]) in ('F', 'W'):
                    return True
            return False

        def _cell_detail(row_obj, cols):
            lines = []
            for c in range(cols):
                try:
                    ch = row_obj[c]
                except (KeyError, IndexError, TypeError):
                    continue
                if hasattr(ch, 'data'):
                    t = ch.data
                    fg = getattr(ch, 'fg', 'default')
                    bg = getattr(ch, 'bg', 'default')
                    bold = getattr(ch, 'bold', False)
                    reverse = getattr(ch, 'reverse', False)
                    attrs = []
                    if fg != 'default':
                        attrs.append(f"fg={fg}")
                    if bg != 'default':
                        attrs.append(f"bg={bg}")
                    if bold:
                        attrs.append("bold")
                    if reverse:
                        attrs.append("reverse")
                    attr_str = (' [' + ','.join(attrs) + ']') if attrs else ''
                else:
                    t = str(ch)
                    attr_str = ''
                if not t:
                    lines.append(f"    col {c:3d}: <empty/stub>{attr_str}")
                else:
                    eaw = unicodedata.east_asian_width(t[0])
                    lines.append(f"    col {c:3d}: {t!r}  eaw={eaw}{attr_str}")
            return lines

        with open(dump_path, 'w', encoding='utf-8') as f:
            f.write("=== PYTE BUFFER DUMP ===\n")
            f.write(f"term_cols={self.term_cols}, term_rows={self.term_rows}\n")
            f.write(f"screen.columns={self.screen.columns}, screen.lines={self.screen.lines}\n")
            f.write(f"char_width={self.char_width}, char_height={self.char_height}\n")
            f.write(f"scroll_offset={self.scroll_offset}\n")
            history_count, total_lines, start_line = self._get_display_info()
            f.write(f"history_count={history_count}, total_lines={total_lines}, start_line={start_line}\n")
            f.write(f"cursor: x={self.screen.cursor.x}, y={self.screen.cursor.y}, "
                    f"hidden={self.screen.cursor.hidden}, "
                    f"cursor_visible(blink)={self.cursor_visible}, hasFocus={self.hasFocus()}\n")
            f.write(f"widget.size={self.width()}x{self.height()}, "
                    f"devicePixelRatioF={self.devicePixelRatioF()}\n")
            if self._cache_pixmap and not self._cache_pixmap.isNull():
                f.write(f"cache_pixmap.size={self._cache_pixmap.width()}x{self._cache_pixmap.height()}, "
                        f"DPR={self._cache_pixmap.devicePixelRatio()}\n")
            else:
                f.write("cache_pixmap: <null>\n")
            f.write("\n=== FONT METRICS (in-process) ===\n")
            for line in font_metrics_lines:
                f.write(line + "\n")
            f.write("\nNote: in row preview, '·' = empty/stub cell, ' ' = real space.\n\n")

            cols = min(self.screen.columns, 200)

            f.write("--- CURRENT SCREEN BUFFER ---\n")
            for row in range(self.screen.lines):
                row_obj = self.screen.buffer[row]
                chars = []
                for col in range(cols):
                    try:
                        ch = row_obj[col]
                        t = ch.data if hasattr(ch, 'data') else str(ch)
                    except (KeyError, IndexError, TypeError):
                        t = ''
                    chars.append(t if t else '·')
                line = ''.join(chars).rstrip()
                f.write(f"  row {row:2d}: |{line}|\n")
                if _row_has_cjk(row_obj, cols):
                    f.write("    -- cell detail (CJK row) --\n")
                    for ln in _cell_detail(row_obj, cols):
                        f.write(ln + "\n")

            f.write("\n--- HISTORY (last 10 lines) ---\n")
            history = self._get_history_top()
            if history:
                h_start = max(0, len(history) - 10)
                for i in range(h_start, len(history)):
                    row_obj = history[i]
                    chars = []
                    for col in range(cols):
                        try:
                            ch = row_obj[col]
                            t = ch.data if hasattr(ch, 'data') else str(ch)
                        except (KeyError, IndexError, TypeError):
                            t = ''
                        chars.append(t if t else '·')
                    line = ''.join(chars).rstrip()
                    f.write(f"  hist {i:3d}: |{line}|\n")
                    if _row_has_cjk(row_obj, cols):
                        f.write("    -- cell detail (CJK row) --\n")
                        for ln in _cell_detail(row_obj, cols):
                            f.write(ln + "\n")

        logger.info(f"[Terminal] Buffer dumped to {dump_path}")

        cache_png = self._debug_save_cache_pixmap()
        if cache_png:
            logger.info(f"[Terminal] Cache pixmap saved to {cache_png}")

        screen_png = self._debug_save_widget_screenshot()
        if screen_png:
            logger.info(f"[Terminal] Widget screenshot saved to {screen_png}")

    @property
    def _screen_history(self):
        """获取屏幕历史（避免重复 hasattr 检查）"""
        return getattr(self.screen, 'history', None)

    @contextmanager
    def _history_snapshot_scope(self):
        """手势级历史快照：作用域内 _get_history_top() 复用同一份拷贝。

        只在 GUI 线程生效（快照存放在实例上，跨线程读取者仍各自持锁拷贝）；
        嵌套进入直接复用外层快照。
        """
        if (self._gesture_history is not None
                or threading.current_thread() is not threading.main_thread()):
            yield
            return
        self._gesture_history = self._get_history_top()
        try:
            yield
        finally:
            self._gesture_history = None

    def _get_history_top(self):
        """获取历史记录顶部的【快照列表】（备用屏幕不显示主屏历史）。

        返回 list(history.top) 的拷贝而非活引用：history.top 是有 maxlen 的 deque，
        feed（未来在读取线程）追加/淘汰会移动元素、令调用方迭代时索引错位甚至越界。
        拷贝是浅拷贝——行对象本身不变（历史里的旧行 pyte 不再 mutate，id 稳定，
        软换行判定仍有效），只把 deque 的并发变动隔离掉。持锁拍快照。
        手势作用域内（_history_gesture）直接返回已拍的快照，不再拷贝。
        """
        snap = self._gesture_history
        if snap is not None and threading.current_thread() is threading.main_thread():
            return snap
        with self._screen_lock:
            if self.screen._in_alt_screen:
                return []
            history = self._screen_history
            return list(history.top) if history else []

    def _get_history_slice(self, start: int, stop: int) -> list:
        """按 [start, stop) 区间拷贝历史行快照（语义同 _get_history_top，只拷区间）。

        渲染每帧都会取历史行；整拷 5000 行 deque 在 20fps 内容帧下是白白的
        每帧开销，绝大多数时间（scroll_offset == 0）可见行全部来自
        screen.buffer，根本不需要碰历史。
        """
        if stop <= start:
            return []
        with self._screen_lock:
            if self.screen._in_alt_screen:
                return []
            history = self._screen_history
            if not history:
                return []
            # islice walks every skipped row. Start at the nearer end of
            # the deque, especially when scrolling just above live output.
            rows = history.top
            size = len(rows)
            stop = min(stop, size)
            if start >= stop:
                return []
            if size - stop < start:
                result = list(itertools.islice(reversed(rows), size - stop, size - start))
                result.reverse()
                return result
            return list(itertools.islice(rows, start, stop))

    def _history_count_locked(self) -> int:
        """历史行数（显示语义：备用屏幕为 0）。调用方须持 _screen_lock。"""
        if self.screen._in_alt_screen:
            return 0
        history = self._screen_history
        return len(history.top) if history else 0

    def _get_history_count(self) -> int:
        """获取历史记录行数（显示语义：备用屏幕上不显示主屏幕的历史记录）。

        非阻塞：锁空闲时精确计算并刷新缓存；锁被别的线程持有（典型：异步
        reflow worker 持锁 100~200ms）时直接返回上次缓存值。滚动条重绘、
        滚轮、dirty tick 都走这里，以前会在锁上排队，把"异步化后全程不冻结"
        的承诺打回原形。缓存在 feed / reflow / 清空历史处顺手刷新。
        """
        lock = self._screen_lock
        if not lock.acquire(blocking=False):
            return self._history_count_cached
        try:
            n = self._history_count_locked()
            self._history_count_cached = n
            return n
        finally:
            lock.release()

    def _raw_history_count(self) -> int:
        """真实历史行数——不做备用屏幕掩蔽。

        _get_history_count() 在备用屏幕返回 0 是显示语义（滚动条/压力点
        不显示主屏历史）；但 resize 在备用屏幕仍会全量 reflow 被保存的
        主屏+历史，预测 reflow 工作量必须用这个真实值，否则 tmux/vim 里
        resize 会被误判为"便宜"而漏回同步路径。
        """
        with self._screen_lock:
            history = self._screen_history
            return len(history.top) if history else 0

    def clear_scrollback(self):
        """一键清空当前终端的回滚历史，保留可见屏幕。

        丢弃上方积累的历史行并释放其内存,然后复位滚动位置、刷新滚动条与重绘。
        对运行中的终端立即生效。
        """
        if self._cleaned_up:
            return
        screen = getattr(self, 'screen', None)
        if screen is None or not hasattr(screen, 'clear_scrollback'):
            return
        # 持锁清空：读取线程可能正 feed 向 history deque append，
        # 无锁清空会触发 "deque mutated during iteration" 崩溃
        if not self._screen_lock.acquire(blocking=False):
            QTimer.singleShot(50, self.clear_scrollback)
            return
        try:
            screen.clear_scrollback()
            self.scroll_offset = 0
            self._history_count_cached = self._history_count_locked()
        finally:
            self._screen_lock.release()
        self._invalidate_search_rows()
        self._invalidate_render_cache()
        self._update_scrollback_level()  # 历史归零 → 压力等级降回 0，指示点消失

    # ---------- 输出规则提醒 ----------

    def _scan_output_alerts(self, text: str):
        """在过滤后的输出上做增量模式匹配（与 feed 同线程，可能是读取线程）。

        - strip_ansi 后再匹配：颜色转义会把关键词切碎；
        - 保留 256 字符尾缓冲拼接下一块：模式被分块切开也不漏；
        - 备用屏幕（vim 等全屏 TUI）不扫描；
        - 命中后静默 _ALERT_MUTE_SECONDS 或直到用户按键，避免连环提醒。
        """
        rules = self._ALERT_COMPILED
        self._pending_alert_word = None
        if self._alert_rules_seen is not rules:
            self._alert_rules_seen = rules
            self._alert_repaint = None
            self._alert_tail = ''
            self._alert_muted_until = 0.0
        now = time.time()
        if now < self._alert_muted_until:
            self._alert_repaint = None
            self._alert_tail = ''
            return
        # 扫描早于 pyte.feed。序列缓冲已拼好跨包的 CSI，按切屏位置划分正文。
        alt = self.screen._in_alt_screen
        start = 0
        for match in self._RE_SCREEN_SWITCH.finditer(text):
            modes, action, resize = match.groups()
            if resize and alt:
                continue
            if modes is not None and not any(
                    mode.lstrip('0') in self._ALT_MODE_PARAMS for mode in modes.split(';')):
                continue
            if modes is not None and alt == (action == 'h'):
                continue
            if not alt and (start < match.start() or self._alert_tail or self._alert_repaint):
                if self._scan_alert_segment(text[start:match.start()], now, rules, final=True):
                    return
            self._alert_tail = ''
            alt = action == 'h'
            # ConPTY sends a home-and-repaint after a resize or a return
            # from the alternate screen. The home CSI can arrive separately.
            self._alert_repaint = 'home' if resize or action == 'l' else None
            start = match.end()
        if alt:
            self._alert_tail = ''
        elif start < len(text):
            self._scan_alert_segment(text[start:], now, rules)

    _ALT_MODE_PARAMS = frozenset(map(str, CompatibleHistoryScreen._ALT_SCREEN_MODES))
    _RE_SCREEN_SWITCH = re.compile(r'\x1b(?:\[\?([0-9;]+)([hl])|c|(\[8;[0-9]+;[0-9]+t))')

    # 颜色可以穿过关键词，光标移动或擦除则分隔两个不相邻的文本片段。
    _RE_ALERT_EDIT = re.compile(r'[\b\v\f]|\x1b(?:[DEM8]|\[[0-9;?]*[@ABCDEFGHJKLMPSTXZ\x60adefrsu])')

    def _finish_alert_word(self, pending):
        if (pending is None or pending is not self._pending_alert_word
                or self._cleaned_up or self._output_cancelled.is_set()
                or self._alert_rules_seen is not self._ALERT_COMPILED):
            return
        self._pending_alert_word = None
        self._alert_tail = ''
        self._alert_muted_until = time.time() + self._ALERT_MUTE_SECONDS
        self.alert_matched.emit(pending[0])

    def _filter_alert_repaint(self, text, final):
        """Drop only rows already visible before a console repaint, never the whole frame."""
        from collections import Counter
        from utils import strip_ansi

        state, self._alert_repaint = self._alert_repaint, None
        if state == 'home':
            if not text.startswith('\x1b[H'):
                return text
            text = text[3:]
            with self._screen_lock:
                screen = self.screen
                grid = screen._saved_main_buffer if screen._in_alt_screen else screen.buffer
                if grid is None:
                    return text
                # Read sparse cells without populating the terminal's blank cells.
                old = Counter(''.join(row[x].data if x in row else ' '
                                      for x in range(screen.columns)).rstrip()
                              for row in grid.values())
                rows = screen.lines
            partial = ''
        else:
            old, rows, partial = state
        paint, end, after = text.partition('\x1b[?25h')
        lines = (partial + paint).split('\n')
        result = []
        for index, line in enumerate(lines):
            last = index == len(lines) - 1
            if rows <= 0:
                result.append('\n'.join(lines[index:]))
                break
            plain = strip_ansi(line).rstrip()
            if last and not end and not final and len(line) < 16384:
                if not plain or any(n and value.startswith(plain) for value, n in old.items()):
                    self._alert_repaint = (old, rows, line)
                    break
            if plain and old[plain]:
                old[plain] -= 1
            else:
                result.append(line)
            if not last:
                result.append('\n')
                rows -= 1
        return ''.join(result) + end + after

    def _scan_alert_segment(self, text, now, rules, *, final=False):
        from utils import strip_ansi
        if self._alert_repaint is not None:
            text = self._filter_alert_repaint(text, final)
        text = self._RE_ALERT_EDIT.sub(' ', text)
        text = text.replace('\r\n', '\n').replace('\r', '\n')
        buf = self._alert_tail + strip_ansi(text)
        # 尾部多留一个前导字符供 ^、\b 等断言判断，截断点本身不能成为匹配起点。
        start = 1 if len(self._alert_tail) > 256 else 0
        for pattern_str, rx in rules:
            match = rx.search(buf, start)
            if match:
                # 分包可能恰好把 FAILED_COUNT 切在下划线前。短暂停顿或进程
                # 结束时仍须提示没有换行的独立单词。
                if not final and match.end() == len(buf) and pattern_str.endswith(r'\b'):
                    self._pending_alert_word = (pattern_str,)
                    break
                self._alert_muted_until = now + self._ALERT_MUTE_SECONDS
                self._alert_tail = ''
                self.alert_matched.emit(pattern_str)
                return True
        self._alert_tail = buf[-257:]
        return False

    def stop_process(self, *, keep_recovery=False):
        """停止进程并清理资源"""
        if self._ssh_recovery is not None and not keep_recovery:
            self._ssh_recovery.dispose()
            self._pending_ssh_password = None
        self._clear_exec_notifier()
        self._failed_process_start = None
        self._preset_delivery = None
        self._startup_input.clear()
        self._retryable_quick_commands.clear()
        self._pending_process_start = None
        self._process_start_token = None
        self._output_cancelled.set()
        self._paste_thumbnails.clear()
        self._pty_retry_timer.stop()
        self._activity_idle_timer.stop()
        self._end_output_activity()
        self._pending_user_command = False
        self._cancel_clipboard_probes()
        # 先断开信号连接，防止在清理过程中触发回调
        if self._signal_bridge:
            try:
                self._signal_bridge.output_received.disconnect()
                self._signal_bridge.process_finished.disconnect()
            except (TypeError, RuntimeError):
                pass  # 信号可能已断开
            self._signal_bridge.deleteLater()
            self._signal_bridge = None

        # 清理后端回调引用（打破循环引用）
        if self._backend:
            self._backend.on_output = None
            self._backend.on_exit = None
            if getattr(self._backend, 'sid', None):
                self._backend.on_frame = None
            if getattr(self._backend, 'sid', None) and self._cleaned_up:
                self._backend.stop(detach=not getattr(self._backend, "end_on_cleanup", False))
            else:
                self._backend.stop()
            self._backend = None
        self._phone_input = None
        self._sync_process_input()

    def cleanup(self):
        """完整清理所有资源（在销毁前调用）"""
        # 标记已清理：Qt 可能在控件销毁前仍投递排队中的鼠标事件，
        # 事件处理器据此提前返回，避免访问已置 None 的定时器导致闪退。
        if not self._cleaned_up:
            self.attention_reset.emit()
        self._cleaned_up = True
        self._is_selecting = False
        self._output_cancelled.set()
        self._cancel_clipboard_probes()
        if self._cwd_future is not None:
            self._cwd_future.cancel()
            self._cwd_future = None
        self._cwd_backend = None

        # 停止所有定时器
        if hasattr(self, 'cursor_timer') and self.cursor_timer:
            self.cursor_timer.stop()
            self.cursor_timer.deleteLater()
            self.cursor_timer = None

        if hasattr(self, 'refresh_timer') and self.refresh_timer:
            self.refresh_timer.stop()
            self.refresh_timer.deleteLater()
            self.refresh_timer = None

        if hasattr(self, '_auto_scroll_timer') and self._auto_scroll_timer:
            self._auto_scroll_timer.stop()
            self._auto_scroll_timer.deleteLater()
            self._auto_scroll_timer = None

        if hasattr(self, '_output_buffer_timer') and self._output_buffer_timer:
            self._output_buffer_timer.stop()
            self._output_buffer_timer.deleteLater()
            self._output_buffer_timer = None

        # resize 防抖与"执行完毕"空闲计时器：不停的话销毁后仍会触发
        # _do_resize_update → 给已清理的 widget 提交 reflow 任务
        for name in ('_resume_timer', '_ime_focus_timer', '_resize_timer', '_activity_idle_timer'):
            timer = getattr(self, name, None)
            if timer is not None:
                try:
                    timer.stop()
                except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
                    pass
        # 在途的搜索 worker 结果作废
        self._search_seq += 1

        # Stop the producer before draining the final recording chunks.
        self.stop_process()
        if hasattr(self, '_output_buffer') and self._output_buffer:
            self._flush_output_buffer()

        # 清理搜索栏
        if hasattr(self, '_search_bar') and self._search_bar:
            self._search_bar.deleteLater()
            self._search_bar = None
        self._search_refresh_timer.stop()
        if hasattr(self, '_search_debounce_timer') and self._search_debounce_timer:
            self._search_debounce_timer.stop()
            self._search_debounce_timer.deleteLater()
            self._search_debounce_timer = None
        if hasattr(self, '_search_line_cache'):
            with self._search_cache_lock:
                self._search_line_cache.clear()

        # 清空缓存
        if hasattr(self, '_color_cache'):
            self._color_cache.clear()
        if hasattr(self, '_wide_char_cache'):
            self._wide_char_cache.clear()
        if hasattr(self, '_visible_color_cache'):
            self._visible_color_cache.clear()
        if hasattr(self, '_search_matches'):
            self._search_matches.clear()

    def closeEvent(self, event):
        """窗口关闭事件 - 清理资源"""
        self.cleanup()
        super().closeEvent(event)

    def clear_screen(self):
        """清屏"""
        if self._cleaned_up:
            return
        if not self._screen_lock.acquire(blocking=False):
            QTimer.singleShot(50, self.clear_screen)
            return
        try:
            self.screen.reset()
            self._history_count_cached = self._history_count_locked()
            self._command_marks.clear()
            self.scroll_offset = 0
        finally:
            self._screen_lock.release()
        self._invalidate_search_rows()
        self._invalidate_render_cache()
        self._update_scrollback_level()

    def refresh_terminal(self):
        """刷新终端显示。按前台是否为全屏 TUI 程序自适应：

        - 普通 shell（非 alt-screen）：顺手发一个 Ctrl+L，清空可见屏幕并把提示符
          重画到顶部（保留滚动历史、保留已输入但未回车的命令）。这样刷新有明确的
          可见反馈，而不是"什么反应都没有"。
        - 前台是全屏 TUI（vim / tmux / claude 等，处于 alt-screen）：**不**清屏、
          **不**注入按键，只走下面的「重绘 + 抖动 PTY 触发 SIGWINCH」，让程序自己
          整屏重画——对它们而言清屏是错的。

        两种情况都会重建渲染缓存，修复本地渲染脏区造成的花屏/错位；都不丢滚动历史，
        区别于 clear_screen（整屏复位）。
        """
        # 先本地重绘，修复纯渲染层的脏区
        self._invalidate_render_cache()

        if self._backend is None:
            return

        # 普通 shell：发 Ctrl+L 清屏并重画提示符，给出可见反馈。用 _write_to_backend
        # 原始写入而非 send_text，避免把这个控制键记进输入历史。alt-screen 下跳过，
        # 以免往 TUI 程序里注入 ^L。
        in_alt_screen = getattr(getattr(self, 'screen', None), '_in_alt_screen', False)
        if not in_alt_screen:
            try:
                self._write_to_backend(b'\x0c')
            except Exception as e:
                logger.warning(f"[Terminal] refresh clear (Ctrl+L) error: {e}")

        # 抖动 PTY 尺寸强制 SIGWINCH：收窄一列 → 等一拍 → 恢复并再重绘。
        # 分两拍（singleShot）是为了让子进程先收到"变窄"的 SIGWINCH 再收到"恢复"的，
        # 避免两次 resize 在内核里被合并成一次而失去效果。
        try:
            if self.term_cols > 1:
                self._backend.resize(self.term_cols - 1, self.term_rows)
                QTimer.singleShot(40, self._restore_pty_size_after_refresh)
            else:
                self._update_pty_size()
        except Exception as e:
            logger.warning(f"[Terminal] refresh resize error: {e}")

    def _restore_pty_size_after_refresh(self):
        """refresh_terminal 抖动后把 PTY 尺寸恢复到当前实际值，并再重绘一次。"""
        if self._backend is None:
            return
        self._update_pty_size()
        self._invalidate_render_cache()

    def is_running(self) -> bool:
        """检查是否有进程在运行"""
        return self._backend is not None and self._backend.is_running

    def is_starting(self) -> bool:
        return self._pending_process_start is not None

    def _accepts_process_input(self) -> bool:
        recovery = getattr(self, "_ssh_recovery", None)
        if recovery is not None and recovery.block_input:
            return False
        return not self._cleaned_up and (self.is_starting() or self.is_running())

    def _sync_process_input(self):
        enabled = self._accepts_process_input()
        attribute = Qt.WidgetAttribute.WA_InputMethodEnabled
        previous = self.testAttribute(attribute)
        if previous != enabled:
            self.setAttribute(attribute, enabled)
        if enabled:
            self._resume_cursor_if_focused()
        else:
            self._preedit_string = ""
            if self.cursor_timer is not None:
                self.cursor_timer.stop()
        if previous != enabled and self.hasFocus() and not self._cleaned_up:
            input_method = QApplication.inputMethod()
            if input_method is not None:
                if not enabled:
                    input_method.reset()
                input_method.update(Qt.InputMethodQuery.ImEnabled | Qt.InputMethodQuery.ImCursorRectangle)
        if not self._cleaned_up:
            self.update()

    def has_started(self) -> bool:
        """区分空白终端和曾经启动过进程的终端，即使后端已经释放。

        新建但未启动的空白终端返回 False，可被复用（如远程 SSH 复用空闲终端）。
        """
        # An SSH launch error still owns the pane and its retry controls.
        return (self._has_started_process or self._backend is not None
                or self._ssh_recovery is not None or self.is_starting())

    def _resume_if_active(self):
        if not self._cleaned_up and self.window().isActiveWindow():
            self.resume_timers()

    def pause_timers(self):
        """暂停/降速定时器（用于窗口失活时减少开销）"""
        self._resume_timer.stop()
        self._timers_paused = True
        if self.cursor_timer:
            self.cursor_timer.stop()
        # 降低 refresh_timer 频率到 200ms（5fps），保持后台更新但减少开销
        if hasattr(self, 'refresh_timer') and self.refresh_timer:
            self.refresh_timer.setInterval(200)

    def resume_timers(self):
        """恢复所有定时器（用于窗口激活时）"""
        self._timers_paused = False
        self._resume_cursor_if_focused()
        # 恢复 refresh_timer 到 50ms（20fps）
        if hasattr(self, 'refresh_timer') and self.refresh_timer:
            self.refresh_timer.setInterval(50)

    def set_light_theme_colors(self, colors: dict, bright_colors: dict,
                                selection_color: tuple, cursor_color: tuple):
        """设置浅色主题颜色"""
        if colors:
            self._current_colors = colors.copy()
        if bright_colors:
            self._current_bright_colors = bright_colors.copy()
        if selection_color:
            self._selection_color = QColor(*selection_color)
        if cursor_color:
            self._cursor_color = QColor(*cursor_color)
        # 清空颜色缓存
        self._color_cache = {}
        self._visible_color_cache = {}
        # 颜色映射变化 → 渲染状态失配，强制下次整屏重绘
        self._render_epoch += 1

    def reset_to_dark_theme_colors(self):
        """重置为深色主题颜色"""
        self._current_colors = self.DEFAULT_COLORS.copy()
        self._current_bright_colors = self.BRIGHT_COLORS.copy()
        self._selection_color = QColor(100, 149, 237, 100)
        self._cursor_color = QColor(200, 200, 200, 180)
        # 清空颜色缓存
        self._color_cache = {}
        self._visible_color_cache = {}
        # 颜色映射变化 → 渲染状态失配，强制下次整屏重绘
        self._render_epoch += 1

    _cwd_executor = None

    @classmethod
    def _get_cwd_executor(cls):
        with cls._reflow_executor_lock:
            if cls._cwd_executor is None:
                from concurrent.futures import ThreadPoolExecutor
                cls._cwd_executor = ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix='terminal-cwd')
            return cls._cwd_executor

    def get_cwd(self) -> Optional[str]:
        """优先读取原生 cwd；失败时返回缓存并在后台查询，不等待 lsof。"""
        # The local ssh process runs from HOME. It cannot tell us a remote
        # shell's cwd and must not change the local project for new tabs.
        if self._ssh_recovery is not None:
            return self._working_dir
        if self._backend is None or not self._backend.is_running:
            return None
        child_pid = getattr(self._backend, '_child_pid', None)
        if sys.platform == 'win32' or not child_pid or self._cleaned_up:
            return None
        if self._cwd_backend is not self._backend:
            if self._cwd_future is not None:
                self._cwd_future.cancel()
            self._cwd_backend = self._backend
            self._cwd_cached = None
            self._cwd_future = None
            self._cwd_retry_after = 0.0
        native = _cwd_via_native(child_pid)
        if native:
            # proc 已给出 cwd；额外 isdir 会在失联的网络挂载点上阻塞。
            self._cwd_cached = native
            if self._cwd_future is not None:
                self._cwd_future.cancel()
                self._cwd_future = None
            return native
        if self._cwd_future is not None and self._cwd_future.done():
            try:
                self._cwd_cached = self._cwd_future.result() or self._cwd_cached
            except Exception:
                logger.debug("cwd lookup failed", exc_info=True)
            self._cwd_future = None
        if self._cwd_future is None and time.monotonic() >= self._cwd_retry_after:
            self._cwd_retry_after = time.monotonic() + 2.0
            self._cwd_future = self._get_cwd_executor().submit(_cwd_via_lsof, child_pid)
        return self._cwd_cached

    def get_content(self) -> str:
        """获取终端当前内容"""
        lines = []
        for row in range(self.screen.lines):
            line = ''.join(self.screen.buffer[row][col].data
                          for col in range(self.screen.columns))
            lines.append(line.rstrip())
        return '\n'.join(lines)

    def debug_special_chars(self) -> str:
        """调试：找出屏幕上所有特殊字符及其Unicode码点"""
        special_chars = {}
        for row in range(min(self.screen.lines, self.term_rows)):
            for col in range(min(self.screen.columns, self.term_cols)):
                char = self.screen.buffer[row][col].data
                if char and char != ' ':
                    # 检查是否是特殊字符（非ASCII或特殊符号）
                    if ord(char) > 127 or char in '_-|+':
                        if char not in special_chars:
                            special_chars[char] = {
                                'unicode': f'U+{ord(char):04X}',
                                'name': char,
                                'positions': []
                            }
                        special_chars[char]['positions'].append((row, col))

        # 格式化输出
        result = "=== 特殊字符列表 ===\n"
        for char, info in sorted(special_chars.items(), key=lambda x: ord(x[0])):
            result += f"'{char}' {info['unicode']} - 出现 {len(info['positions'])} 次\n"
        return result

    def _get_visible_content(self) -> str:
        """获取当前可见区域的内容（包括历史记录部分）- 优化版本"""
        history = self._get_history_top()
        history_count = len(history)
        total_lines = history_count + self.term_rows
        display_start = max(0, total_lines - self.term_rows - self.scroll_offset)
        term_cols = self.term_cols
        buffer = self.screen.buffer

        lines = []
        for display_row in range(self.term_rows):
            line_idx = display_start + display_row
            if line_idx >= total_lines:
                break

            if line_idx < history_count:
                buffer_line = history[line_idx]
            else:
                buffer_row = line_idx - history_count
                if 0 <= buffer_row < self.term_rows:
                    buffer_line = buffer[buffer_row]
                else:
                    continue

            # 预分配列表，减少动态扩展开销
            chars = [' '] * term_cols
            for col in range(term_cols):
                try:
                    char = buffer_line[col]
                    char_data = getattr(char, 'data', None)
                    if char_data is None:
                        char_data = char if isinstance(char, str) else ' '
                    chars[col] = char_data if char_data else ' '
                except (KeyError, IndexError, TypeError):
                    pass  # 保持默认空格
            lines.append(''.join(chars).rstrip())

        # 移除末尾空行
        while lines and not lines[-1]:
            lines.pop()

        return '\n'.join(lines)

    # ==================== 分屏自定义标签 ====================

    def get_split_label(self):
        """返回当前分屏的自定义名称（未命名时为 None）"""
        return self._split_label

    def set_split_label(self, name):
        """设置或清除分屏自定义名称。

        传入非空字符串：在窗格顶部显示一条标题栏（占据布局空间，内容相应下移）。
        传入 None 或空串：隐藏标题栏，恢复默认的「无标签」状态。
        """
        name = (name or "").strip()
        self._split_label = name or None
        self._sync_header_bar()

    def set_pane_handle_visible(self, visible: bool):
        """所在标签页是否有多个窗格：有 → 每个窗格顶部显示一条把手（可拖动挪位置、
        双击改名）；只剩一个窗格 → 收起（除非它有自定义名称）。"""
        visible = bool(visible)
        if visible == self._pane_handle_visible:
            return
        self._pane_handle_visible = visible
        self._sync_header_bar()

    def _sync_header_bar(self):
        """按「有自定义名称 或 是分屏里的窗格」决定顶部标题栏/把手是否显示。"""
        show = bool(self._split_label) or self._pane_handle_visible
        if show:
            if self._header_bar is None:
                self._create_header_bar()
            self._header_label.setText(self._split_label or t("split.pane_default"))
            self._header_label.setStyleSheet(
                "color:palette(window-text);background:transparent;font-size:12px;font-weight:bold;"
                if self._split_label else
                "color:palette(window-text);background:transparent;font-size:12px;")
            if self._header_clear_btn is not None:
                self._header_clear_btn.setVisible(bool(self._split_label))
            self._header_h = self.HEADER_HEIGHT
            self._position_header_bar()
            self._header_bar.show()
            self._header_bar.raise_()
        else:
            self._header_h = 0
            if self._header_bar is not None:
                self._header_bar.hide()
        # 顶部留白变化 → 重算行数并整屏重绘，滚动条/指示点随标题栏高度重新定位
        self._position_scrollbar()
        if self._scrollback_dot_btn is not None and self._scrollback_dot_btn.isVisible():
            self._position_scrollback_dot()
        self._invalidate_render_cache()
        self._sync_layout_size()
        self.update()

    def _create_header_bar(self):
        """创建分屏标题栏 overlay（把手 + 名称文字 + 重命名/清除按钮）"""
        self._header_bar = _PaneHandleBar(self)
        lay = QHBoxLayout(self._header_bar)
        lay.setContentsMargins(6, 0, 4, 0)
        lay.setSpacing(4)

        grip = QLabel("⋮⋮")
        grip.setStyleSheet("color:palette(window-text);background:transparent;font-size:12px;")
        self._header_grip = grip
        lay.addWidget(grip)

        self._header_label = QLabel("")
        self._header_label.setStyleSheet(
            "color:palette(window-text);background:transparent;font-size:12px;font-weight:bold;"
        )

        rename_btn = QPushButton("✎")
        rename_btn.setFixedSize(18, 18)
        rename_btn.setStyleSheet(
            "QPushButton{color:palette(window-text);background:transparent;border:none;font-size:12px;}"
            "QPushButton:hover{color:#667eea;}"
        )
        rename_btn.clicked.connect(self.rename_split_requested.emit)
        self._header_rename_btn = rename_btn

        clear_btn = QPushButton("×")
        clear_btn.setFixedSize(18, 18)
        clear_btn.setStyleSheet(
            "QPushButton{color:palette(window-text);background:transparent;border:none;font-size:15px;}"
            "QPushButton:hover{color:#ff6b6b;}"
        )
        clear_btn.clicked.connect(lambda: self.set_split_label(None))
        self._header_clear_btn = clear_btn

        lay.addWidget(self._header_label)
        lay.addStretch(1)
        self._restore_pane_btn = QPushButton()
        self._restore_pane_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._restore_pane_btn.setStyleSheet(
            "QPushButton{background:#51517c;color:white;border-radius:3px;padding:0 5px;font-size:12px;}"
            "QPushButton:hover{background:#6868a0;}")
        self._restore_pane_btn.clicked.connect(self._restore_enlarged_pane)
        self._restore_pane_btn.hide()
        lay.addWidget(self._restore_pane_btn)
        lay.addWidget(rename_btn)
        lay.addWidget(clear_btn)

        self._header_bar.setStyleSheet("background:transparent;")
        self._header_bar.setCursor(Qt.CursorShape.OpenHandCursor)

        self.apply_language()

    def _restore_enlarged_pane(self):
        import drag_feedback
        drag_feedback.restore_zoom(self._owner_window)
        self.setFocus()

    def apply_language(self):
        if self._ssh_recovery is not None:
            self._ssh_recovery.apply_language()
        if self._scrollback_dot_btn is not None:
            self._scrollback_dot_btn.setToolTip(self.scrollback_tooltip())
        if self._header_bar is not None:
            self._header_label.setText(self._split_label or t("split.pane_default"))
            tooltip = t("split.handle_tooltip")
            if sys.platform == 'darwin':
                tooltip = tooltip.replace('Alt', 'Option')
            self._restore_pane_btn.setText('⧉  ' + t('pane.restore'))
            self._header_bar.setToolTip(tooltip)
            self._header_grip.setToolTip(tooltip)
            self._header_rename_btn.setToolTip(t("ctx.rename_split"))
            self._header_clear_btn.setToolTip(t("split.clear_name"))
        if self._inline_rename_editor is not None:
            self._inline_rename_editor.setPlaceholderText(t("split.rename_placeholder"))

    def _position_header_bar(self):
        """把标题栏铺满窗格顶部"""
        if self._header_bar is not None:
            self._header_bar.setGeometry(0, 0, self.width(), self.HEADER_HEIGHT)

    # ==================== 就地改名 ====================

    def start_inline_rename(self, suggestions=None):
        """在窗格顶部把手上直接改名（不弹对话框）。

        输入框盖在名称文字的位置上，附带一个下拉：suggestions 里是本项目
        常用的名称，点一下即选中；回车/失焦提交，Esc 取消，留空 = 清除名称。
        把手当前没显示（单窗格且没命名）时先临时把它亮出来。
        """
        from widgets import InlineRenameEdit
        from PyQt6.QtWidgets import QCompleter
        from PyQt6.QtCore import QStringListModel
        self.cancel_inline_rename()
        was_hidden = self._header_h == 0
        if was_hidden:
            self._pane_handle_visible = True
            self._sync_header_bar()
        bar = self._header_bar
        editor = InlineRenameEdit(bar)
        editor.setText(self._split_label or "")
        editor.selectAll()
        editor.setPlaceholderText(t("split.rename_placeholder"))
        left = self._header_label.geometry().left()
        right = (self._header_rename_btn.geometry().left() - 6
                 if self._header_rename_btn is not None else bar.width() - 8)
        editor.setGeometry(left, 2, max(80, right - left), bar.height() - 4)
        editor.setStyleSheet(
            "QLineEdit{background:#282c34;color:#ffffff;border:1px solid #667eea;"
            "border-radius:3px;padding:0px 4px;font-size:12px;}"
        )
        names = [n for n in (suggestions or []) if n]
        if names:
            completer = QCompleter(QStringListModel(names, editor), editor)
            completer.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)
            completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            completer.activated[str].connect(
                lambda text, e=editor: (e.setText(text), e._commit()))
            editor.setCompleter(completer)
        editor.committed.connect(lambda text: self._finish_inline_rename(text, was_hidden))
        editor.cancelled.connect(lambda: self._finish_inline_rename(None, was_hidden))
        self._inline_rename_editor = editor
        editor.show()
        editor.raise_()
        editor.setFocus()
        if names:
            # 一亮出来就把候选列表展开，看到即选
            QTimer.singleShot(0, lambda e=editor: e.completer() and e.completer().complete())

    def cancel_inline_rename(self):
        ed = self._inline_rename_editor
        self._inline_rename_editor = None
        if ed is not None:
            ed.deleteLater()

    def _finish_inline_rename(self, text, was_hidden):
        """text=None 表示取消。"""
        ed = self._inline_rename_editor
        self._inline_rename_editor = None
        if ed is not None:
            ed.deleteLater()
        if was_hidden:
            self._pane_handle_visible = False   # 临时亮出来的把手，改完按规则收起
        if text is None:
            self._sync_header_bar()
            self.setFocus()
            return
        name = (text or "").strip()
        self.set_split_label(name)
        if name:
            self.split_label_committed.emit(name)
        self.setFocus()

    # ==================== 字体缩放 ====================

    def set_independent_font_size(self, enabled):
        self.independent_font_size = enabled
        owner = getattr(self, '_owner_window', None)
        if owner is not None:
            self.apply_window_font_size(owner._content_point_size)
            owner._checkpoint_workspace()

    def apply_window_font_size(self, point_size):
        if not self.independent_font_size:
            self.apply_font_size(point_size)

    def _zoom_in(self):
        """放大字体"""
        current_size = self.term_font.pointSize()
        if current_size < 32:
            self.apply_font_size(current_size + 1)

    def _zoom_out(self):
        """缩小字体"""
        current_size = self.term_font.pointSize()
        if current_size > 8:
            self.apply_font_size(current_size - 1)

    def apply_font_family(self, family):
        from content_fonts import content_font
        font = content_font(self._default_term_font, family, self.term_font.pointSize())
        if self.term_font != font:
            self.term_font = font
            self._refresh_font_metrics()

    def apply_font_size(self, point_size: int):
        """设置终端字号：字体度量与重绘立即生效，网格重算走 resize 防抖。

        网格重算（_update_terminal_size）在满历史时是一次 O(历史) 的全量
        reflow（真实内容实测 100~200ms），以前每按一次 Cmd+± 就同步执行一次，
        多分屏下还会对每个终端串行来一遍。改为复用 150ms 的 resize 防抖：
        连按只在停手后 reflow 一次。防抖窗口内文本按新字号、旧网格渲染，
        右/下缘可能短暂溢出或留白，150ms 后收敛。
        """
        if self.term_font.pointSize() == point_size:
            return
        self.term_font.setPointSize(point_size)
        self._refresh_font_metrics()

    def _refresh_font_metrics(self):
        self._calculate_char_size()
        self._resize_pending = True
        self._resize_timer.start(150)
        self._invalidate_render_cache()

    # ==================== 保存到文件 ====================

    def _save_to_file(self):
        """保存终端内容到文件"""
        from datetime import datetime
        default_name = f"terminal_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"

        file_path, _ = QFileDialog.getSaveFileName(
            self, "保存终端内容", default_name,
            "文本文件 (*.txt);;所有文件 (*)"
        )

        if file_path:
            # _get_all_content 自持 _screen_lock，防与读取线程 feed 竞态
            content = self._get_all_content()
            try:
                with open(file_path, 'w', encoding='utf-8') as f:
                    f.write(content)
            except Exception as e:
                logger.error(f"Save error: {e}")

    # ==================== 清屏 ====================

    def _clear_screen_keep_history(self):
        """清除屏幕内容但保留历史（发送 clear 命令）"""
        # 发送 Ctrl+L（清屏快捷键）
        self._write_to_backend(b'\x0c')

    def _open_current_directory(self):
        """在文件管理器中打开终端当前工作目录"""
        cwd = self.get_cwd()
        if not cwd or not os.path.isdir(cwd):
            cwd = self._working_dir
        if cwd and os.path.isdir(cwd):
            QDesktopServices.openUrl(QUrl.fromLocalFile(cwd))

    def _copy_current_directory(self):
        """复制终端当前工作目录路径到剪贴板"""
        cwd = self.get_cwd()
        if not cwd or not os.path.isdir(cwd):
            cwd = self._working_dir
        if cwd:
            clipboard = QApplication.clipboard()
            clipboard.setText(cwd)

    def _get_default_shell(self) -> str:
        """获取系统默认 shell"""
        if sys.platform == 'win32':
            # 与 dialogs.get_default_shell 保持一致：默认 cmd.exe，
            # PowerShell 偶发启动失败会导致终端起不来
            if shutil.which('cmd.exe'):
                return 'cmd.exe'
            return os.environ.get('COMSPEC', 'cmd.exe')
        else:
            user_shell = os.environ.get('SHELL', '')
            if user_shell and shutil.which(os.path.basename(user_shell)):
                return os.path.basename(user_shell)
            for shell in ['zsh', 'bash', 'sh']:
                if shutil.which(shell):
                    return shell
            return 'sh'

    def _execute_commands(self, commands: list, on_delivered=None):
        """执行多个命令（依次执行）"""
        if self._cleaned_up or not commands:
            return
        commands = list(commands)
        backend = self._backend
        session = self._process_start_token
        was_running = self.is_running()

        def deliver():
            if self._cleaned_up or self._process_start_token is not session or self._backend is not backend:
                return
            if not was_running:
                self._start_and_execute(commands, on_delivered)
                return
            for cmd in commands:
                if self._backend is not backend or self._process_start_token is not session:
                    return
                if not self._write_to_backend((cmd + '\r').encode('utf-8')):
                    return
                self._reset_input_line()
                if cmd.strip() and not self._recording_input:
                    self.input_recorded.emit(cmd)
            if on_delivered is not None:
                on_delivered()

        if not self._defer_native_paste_input(deliver):
            deliver()

    def _queue_startup_commands(self, commands, on_delivered=None):
        batch = tuple(commands)
        self._retryable_quick_commands.append((batch, on_delivered))
        self._startup_input.append(lambda: self._execute_commands(batch, on_delivered))

    def _start_and_execute(self, commands: list, on_delivered=None):
        """启动终端并执行命令"""
        if self._cleaned_up or not commands:
            return
        if self._ssh_recovery is not None and (self._ssh_recovery.block_input or not self.is_running()):
            return
        if self.is_starting():
            self._queue_startup_commands(commands, on_delivered)
        elif self.is_running():
            self._execute_commands(commands, on_delivered)
        else:
            cwd = getattr(self, '_working_dir', None) or str(Path.home())
            self.start_process([self._get_default_shell()], cwd=cwd, quick_batches=[(commands, on_delivered)])
