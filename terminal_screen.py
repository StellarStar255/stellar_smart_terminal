"""
终端屏幕层（从 terminal_widget.py 拆出，行为不变）

pyte 的扩展与纯函数 reflow 逻辑：
- CompatibleHistoryScreen：pyte.HistoryScreen 兼容层 + 备用屏幕(1049/47/1047)
  + DECCKM/Bracketed Paste 追踪 + REP + resize 完整 reflow + 软换行追踪
- reflow_rows / map_reflow_position / _cell_is_blank：按新宽度重排的纯函数
- 模块导入即注册 pyte 缺失的 REP、SU、SD 分发

terminal_widget 对外再导出上述符号，既有 import 路径不变。
"""
import bisect
import re
import sys
import unicodedata
from collections import namedtuple
from copy import copy
from dataclasses import dataclass, field
from functools import lru_cache, wraps

import pyte
from wcwidth import wcswidth
from pyte.screens import Char, StaticDefaultDict, wcwidth

from terminal_graphics import TerminalGraphics

# 交互等待页脚标记：只在程序等待用户操作期间显示、回答后即消失的文案
# （Claude Code 确认框的 "Esc to cancel"、CLI 的 y/n 询问等）。
# 不能用问题正文（如 "Do you want"）做标记——回答后正文会残留在回显里。
# 注意不要加 "esc to interrupt"，那是 Claude 运行中显示的，不是等待操作。
INTERACTION_MARKERS = (
    'esc to cancel',
    'esc to exit',
    'enter to confirm',
    'press enter to continue',
    '(y/n',
    '[y/n',
    'y/n)',
    'yes/no',
)

# 只给 OSC 8 覆盖的单元格附加地址。滚动和重排沿用原有的字符对象。
LinkedChar = namedtuple("LinkedChar", (*Char._fields, "hyperlink"))


# Common immutable cells can be shared by every scrollback line.
_PLAIN_CELLS = {c: Char(c) for c in map(chr, range(32, 127))}
_REVERSE_BLANK = Char(" ", reverse=True)


@lru_cache(maxsize=128)
def _ascii_cells(attrs):
    # Populate lazily so a stream of one-off RGB colours costs one cell each.
    return _PLAIN_CELLS if attrs == Char(" ") else {}


@lru_cache(maxsize=8192)
def _glyph_cell(attrs, char):
    return attrs._replace(data=char)


# pyte 0.8 未实现 REP (CSI Pn b) —— 把前一个图形字符重复 N 次。
# nvidia-smi / watch / 部分现代 CLI 会用 "─\x1b[60b" 这种方式画横线，
# 不注册这个分发会导致整段重复被静默丢弃（表格横线只剩一两格）。
# pyte.Stream 在实例化时就把 csi 表捕获进 dispatcher 协程，所以必须
# 在任何 Stream 创建之前就往类属性里写。
if 'b' not in pyte.Stream.csi:
    pyte.Stream.csi['b'] = 'repeat'
pyte.Stream.csi.setdefault('S', 'scroll_up')
pyte.Stream.csi.setdefault('T', 'scroll_down')


def _cell_width(data):
    return wcwidth(data) if len(data) == 1 else wcswidth(data)


def _cell_is_blank(ch) -> bool:
    """单元格在视觉上是否等同于「空」（可被逻辑行尾部裁剪）。

    带背景色 / 反显 / 下划线 / 删除线的空格是可见内容（如 TUI 的色块），
    不能当作空白裁掉。
    """
    data = ch.data
    return ((data == ' ' or data == '') and ch.bg == 'default'
            and not ch.reverse and not ch.underscore and not ch.strikethrough
            and not getattr(ch, 'hyperlink', None))


def reflow_rows(rows, soft_flags, new_columns, old_columns=None, *, default_char=None, defer_dense=False):
    """把物理行按软换行标记拼成逻辑行，再按 new_columns 重新折行（纯函数）。

    输入格式：
        rows        —— 物理行列表；每行是按列号升序的 [(col, Char), ...]，
                       或等价的稀疏 dict {col: Char}（按需惰性转换，调用方可
                       直接传入 pyte 的行对象，免去为快路径行做提取的开销）；
                       行内可有空洞；宽字符占两格：本体 Char 在 col，
                       stub（data == ''）在 col+1（行尾放不下 stub 时可缺失）。
        soft_flags  —— soft_flags[i] 为 True 表示第 i 行与下一行同属一个逻辑行
                       （终端 DECAWM 自动换行）。
        new_columns —— 新的终端列宽。
        defer_dense —— 收窄屏幕时，稠密行暂用可迭代的列/字符对，跳过被淘汰行的字典构造。
        default_char —— 提供时直接构建屏幕行，避免保留整段历史的临时元组。
        old_columns —— 旧列宽；用于把软换行行的尾部空洞补齐到整行宽度，
                       保持逻辑行内的相对位置（None 时不补）。

    返回 (new_rows, new_soft_flags, row_map)：
        new_rows / new_soft_flags —— 新物理行（[(col, Char), ...] 格式）与软换行
            标记；未受影响的行（单行逻辑行且宽度放得下）原样返回**同一个对象**
            （列表或 dict，与传入一致），调用方可借对象身份复用原行容器（性能关键）。
        row_map —— (old_starts, new_starts)，均为与行列表平行的
            [(logical_idx, start_offset), ...]，start_offset 是该物理行行首
            在逻辑行内的列偏移；配合 map_reflow_position 做光标重定位。

    规则：
        · 宽字符不跨行切断：行尾只剩 1 列放不下时整体挪到下一行；
        · 全空逻辑行保留为一个空物理行（段落间空行不丢）；
        · 逻辑行尾部的空白单元格（_cell_is_blank）与空洞被裁剪，
          避免被擦除产生的整行尾部空格在变窄时折出多余空行。
    """
    # 列宽不变（纯行数变化）：折行布局完全不变，整体直通（行数迁移由调用方
    # 在屏幕/历史之间重新分配，这里只需给出恒等映射）
    if old_columns is not None and old_columns == new_columns:
        starts = []
        li = 0
        off = 0
        for idx, flag in enumerate(soft_flags):
            starts.append((li, off))
            if flag and idx < len(rows) - 1:
                off += old_columns
            else:
                li += 1
                off = 0
        return list(rows), list(soft_flags), (starts, starts)

    out_rows, out_soft = [], []

    def append_rebuilt(cells):
        # Materialize just one row at a time. Keep the public list format
        # unless the screen supplied a default for sparse cells.
        if default_char is None:
            out_rows.append(cells if isinstance(cells, list) else list(cells))
        else:
            line = StaticDefaultDict(default_char)
            line.update(cells)
            out_rows.append(line)

    def append_dense(chars):
        for start in range(0, len(chars), new_columns):
            pairs = enumerate(chars[start:start + new_columns])
            if defer_dense:
                out_rows.append(pairs)
            else:
                append_rebuilt(pairs)
            new_starts.append((li, start))
            out_soft.append(start + new_columns < len(chars))

    @lru_cache(maxsize=4)
    def ordered_keys(count):
        return list(range(count))

    old_starts, new_starts = [], []
    wcw = _cell_width
    li = 0  # 逻辑行序号
    i, n = 0, len(rows)
    while i < n:
        # 找到当前逻辑行覆盖的物理行区间 [i, j]
        j = i
        while j < n - 1 and soft_flags[j]:
            j += 1

        # ---- 快路径：单行逻辑行且新宽度放得下 → 原样透传（零拷贝/零提取）----
        if i == j:
            row = rows[i]
            if not row:
                fits = True
            else:
                if type(row) is list:
                    last_col, last_ch = row[-1]
                else:
                    last_col = max(row)
                    last_ch = row[last_col]
                data = last_ch.data
                width = 2 if (data and wcw(data) == 2) else 1
                fits = last_col + width <= new_columns
            if fits:
                old_starts.append((li, 0))
                new_starts.append((li, 0))
                out_rows.append(row)
                out_soft.append(False)
                li += 1
                i = j + 1
                continue

        # Dense terminal logs have sequential dictionary keys. Avoid
        # sorting and allocating (column, cell) tuples for every glyph on
        # both shrink and expansion. Keep sparse edits and wide cells below.
        tail = rows[j]
        end = tail.get(len(tail) - 1) if isinstance(tail, dict) else None
        if (end and end.data and end.data.isascii() and not _cell_is_blank(end)
                and old_columns is not None):
            chars = []
            for k in range(i, j + 1):
                part = rows[k]
                if not isinstance(part, dict) or (k < j and len(part) != old_columns):
                    break
                if list(part) != ordered_keys(len(part)):
                    break
                chars.extend(part.values())
            else:
                text = ''.join([c[0] for c in chars])
                if text.isascii() and len(text) == len(chars):
                    for k in range(i, j + 1):
                        old_starts.append((li, (k - i) * old_columns))
                    append_dense(chars)
                    li += 1
                    i = j + 1
                    continue

        # ---- 慢路径：惰性转换为有序单元格列表 ----
        conv = [r if type(r) is list else sorted(r.items())
                for r in (rows[k] for k in range(i, j + 1))]

        # 定位逻辑行尾部空白裁剪点（最后一个「有意义」单元格的 (行, 行内下标)）
        k_last, idx_last = -1, -1
        for k in range(j - i, -1, -1):
            cells = conv[k]
            for idx in range(len(cells) - 1, -1, -1):
                if not _cell_is_blank(cells[idx][1]):
                    k_last, idx_last = k, idx
                    break
            if k_last >= 0:
                break

        if k_last < 0:
            # 全空逻辑行 → 保留一个空物理行（段落间空行不丢）
            line_off = 0
            for k in range(i, j + 1):
                old_starts.append((li, line_off))
                line_off += old_columns if old_columns is not None else 0
            out_rows.append([])
            out_soft.append(False)
            new_starts.append((li, 0))
            li += 1
            i = j + 1
            continue

        # ---- 子快路径：稠密、纯 ASCII 的逻辑行（被折行的长 ASCII 行最常见）----
        # 拼接 Char 引用列表后按宽度切片，单元格由 C 级 enumerate 一次性产出，
        # 避免逐格 Python 循环（性能关键：20000 行历史 reflow 的主要开销在这里）。
        # 宽字符/组合字符/stub（''）经 join+isascii/长度校验排除，转入通用路径。
        dense = True
        for k in range(k_last + 1):
            cells = conv[k]
            m = len(cells)
            if (not cells or cells[0][0] != 0 or cells[-1][0] != m - 1
                    or (k < k_last and old_columns is not None
                        and m != old_columns)):
                dense = False
                break
            # data 是 Char（namedtuple）的第 0 个字段，c[1][0] 为 C 级索引访问；
            # join 后整体 isascii + 长度比对：'' stub（长度短缺）与多字符组合
            # 数据（长度超出）都会失配
            datas = ''.join([c[1][0] for c in cells])
            if len(datas) != m or not datas.isascii():
                dense = False
                break
        if dense:
            chars = []
            line_off = 0
            for k in range(j - i + 1):
                old_starts.append((li, line_off))
                if k > k_last:
                    line_off += old_columns if old_columns is not None else 0
                    continue
                cells = conv[k]
                if k == k_last:
                    cells = cells[:idx_last + 1]
                chars += [c[1] for c in cells]
                line_off = len(chars)
            append_dense(chars)
            li += 1
            i = j + 1
            continue

        # ---- 通用路径（单遍融合）：边拼接边按 new_columns 折行 ----
        # Char 是 immutable namedtuple，全程引用复用，不逐字符新建对象。
        cur = []
        cur_append = cur.append
        ccol = 0       # 当前新行内的列位置
        off = 0        # 逻辑行内的列偏移
        row_start = 0  # 当前新行行首的逻辑偏移
        line_off = 0   # 当前物理行行首在逻辑行内的列偏移
        for k in range(j - i + 1):
            old_starts.append((li, line_off))
            if k > k_last:
                # 裁剪点之后的纯空白行：只占位（光标映射用），不产出内容
                line_off += old_columns if old_columns is not None else 0
                continue
            cells = conv[k]
            m = idx_last + 1 if k == k_last else len(cells)
            pos = 0
            idx = 0
            while idx < m:
                col, ch = cells[idx]
                idx += 1
                if col > pos:
                    # 行内空洞：不产生单元格，只推进列位置，可跨行切分
                    rem = col - pos
                    pos = col
                    while rem:
                        space = new_columns - ccol
                        if space <= 0:
                            append_rebuilt(cur)
                            out_soft.append(True)
                            new_starts.append((li, row_start))
                            cur = []
                            cur_append = cur.append
                            ccol = 0
                            row_start = off
                            space = new_columns
                        take = rem if rem < space else space
                        ccol += take
                        off += take
                        rem -= take
                data = ch[0]  # Char 是 namedtuple，data 是第 0 个字段（C 级索引）
                if data and wcw(data) == 2:
                    stub = None
                    if idx < m and cells[idx][0] == col + 1 \
                            and cells[idx][1][0] == '':
                        stub = cells[idx][1]
                        idx += 1
                    if ccol + 2 > new_columns and ccol > 0:
                        # 宽字符放不下（行尾只剩 1 列）→ 整体挪到下一行，不切断
                        append_rebuilt(cur)
                        out_soft.append(True)
                        new_starts.append((li, row_start))
                        cur = []
                        cur_append = cur.append
                        ccol = 0
                        row_start = off
                    cur_append((ccol, ch))
                    if ccol + 1 < new_columns:
                        cur_append((ccol + 1, stub if stub is not None
                                    else ch._replace(data='')))
                    ccol += 2
                    off += 2
                    pos = col + 2
                else:
                    if ccol >= new_columns:
                        append_rebuilt(cur)
                        out_soft.append(True)
                        new_starts.append((li, row_start))
                        cur = []
                        cur_append = cur.append
                        ccol = 0
                        row_start = off
                    cur_append((ccol, ch))
                    ccol += 1
                    off += 1
                    pos = col + 1
            # 软换行行（非裁剪点行）尾部空洞补齐到旧整行宽度，保持行内相对位置。
            # 例外：尾部恰空 1 列且下一行行首是宽字符 —— 这是「宽字符放不下被整体
            # 挪到下一行」留下的折行痕迹，不是内容，补进去会让拉宽后的行多出空格。
            if k < k_last and old_columns is not None and pos < old_columns:
                gap = old_columns - pos
                if gap == 1:
                    nxt_cells = conv[k + 1]
                    if nxt_cells:
                        c0, ch0 = nxt_cells[0]
                        d0 = ch0.data
                        if c0 == 0 and d0 and wcw(d0) == 2:
                            gap = 0
                if gap:
                    pos += gap
                    rem = gap
                    while rem:
                        space = new_columns - ccol
                        if space <= 0:
                            append_rebuilt(cur)
                            out_soft.append(True)
                            new_starts.append((li, row_start))
                            cur = []
                            cur_append = cur.append
                            ccol = 0
                            row_start = off
                            space = new_columns
                        take = rem if rem < space else space
                        ccol += take
                        off += take
                        rem -= take
            line_off += pos
        append_rebuilt(cur)
        out_soft.append(False)
        new_starts.append((li, row_start))
        li += 1
        i = j + 1

    return out_rows, out_soft, (old_starts, new_starts)


def map_reflow_position(row_map, old_row, old_col):
    """把 reflow 前的 (物理行号, 列号) 映射到 reflow 后的 (物理行号, 列号)。

    row_map 来自 reflow_rows 的第三个返回值。返回的列号未做 clamp
    （光标可能停在被裁剪的尾部空白之后），调用方按需夹紧。
    """
    old_starts, new_starts = row_map
    if not old_starts or not new_starts:
        return 0, 0
    if old_row >= len(old_starts):
        old_row = len(old_starts) - 1
    li, start = old_starts[old_row]
    off = start + (old_col if old_col > 0 else 0)
    # 找同一逻辑行内 start_offset <= off 的最后一个新行
    idx = bisect.bisect_right(new_starts, (li, off)) - 1
    if idx < 0:
        idx = 0
    nli, ns = new_starts[idx]
    if nli != li:
        # 防御：不应发生（每个逻辑行至少产出一行）；回退到该逻辑行首行
        idx = min(bisect.bisect_left(new_starts, (li, 0)), len(new_starts) - 1)
        ns = new_starts[idx][1]
    return idx, off - ns


@dataclass
class _ResizeRedraw:
    anchors: dict[int, tuple[int, str]]
    end: int
    cursor_start: int
    forced_breaks: dict[int, tuple[int, str]]
    previous: str = ""
    readline: bool = False
    coloured: bool = False
    started: bool = False
    erased: bool = False
    up: int = 0
    matched: str = ""
    saved: dict = field(default_factory=dict)


@dataclass
class _ReadlineContinuation:
    """Track only the unchanged portion of a coloured prompt redraw."""
    remaining: str
    repeat: str = ''
    column: int = 0
    coloured: bool = False
    after_sgr: bool = False

    def draw(self, screen, text):
        # Readline prints the first glyph of a continuation twice, separated
        # by CR, to force a wrap. Invisible escapes can put that CR before
        # the actual margin. Preserve the new row's first glyph and cursor.
        repeat, self.repeat = self.repeat, ''
        visible = text.replace(' ', '')
        if self.coloured and repeat and not screen.cursor.x and text.startswith(repeat):
            rest = text[len(repeat):].replace(' ', '')
            if self.remaining.startswith(rest):
                column = self.column
                if column != 1:
                    if column:
                        screen.buffer[screen.cursor.y].pop(column - 1, None)
                        screen.dirty.add(screen.cursor.y)
                    screen.linefeed()
                if not column:  # The duplicated byte was the SGR terminator.
                    text = text[len(repeat):]
                visible = rest
        if self.remaining.startswith(visible):
            self.remaining = self.remaining[len(visible):]
        else:
            screen._readline_tail = None
        return text


def _bind_history_events(cls):
    """Install pyte's event hooks once, outside the per-cell attribute lookup path."""
    events = getattr(pyte.HistoryScreen, '_wrapped', None)
    if not events:
        return cls

    def wrap(event, handler):
        @wraps(handler)
        def dispatch(self, *args, **kwargs):
            self.before_event(event)
            result = handler(self, *args, **kwargs)
            self.after_event(event)
            return result
        return dispatch

    # pyte 0.8 normally constructs a wrapper on every event lookup and
    # checks the event set even for ordinary reads of cursor, columns, etc.
    for event in events:
        setattr(cls, event, wrap(event, getattr(cls, event)))
    cls.__getattribute__ = pyte.Screen.__getattribute__
    return cls


@_bind_history_events
class CompatibleHistoryScreen(pyte.HistoryScreen):
    """兼容性修复：处理新版 pyte 传递的 private 参数
    并实现备用屏幕缓冲区（mode 1049/47/1047），pyte 0.8 原生不支持。
    """

    # 备用屏幕相关的私有模式号
    _ALT_SCREEN_MODES = frozenset({47, 1047, 1049})

    def __init__(self, *args, **kwargs):
        self._conpty_resize = None
        self._resize_redraw = None
        self._readline_tail = None
        self._readline_origin = None
        self._startup_resize = False
        self._sgr_fragment = ""
        self._activity_rows = {}
        self._drew_text = False
        self.graphics = TerminalGraphics()
        super().__init__(*args, **kwargs)
        self.buffer.default_factory = self._new_row
        # 累计推入历史的总行数（用于滚动位置稳定化）
        self._total_history_lines = 0
        # 软换行标记直接挂在行对象上（line.soft_wrapped，见 is_soft_wrapped）。
        # 以前按 id(line) 登记在集合里：行被历史 deque 淘汰后 id 会被新行复用，
        # 集合里的陈旧 id 让新写的短行被误判成软换行（复制少换行、双击选词跨行、
        # resize 拼错行）。挂在对象上则生命周期与行一致，无需任何清理。
        self._in_draw = False
        self._used_fallback_draw = False

        # 备用屏幕缓冲区支持
        self._in_alt_screen = False
        self._saved_main_buffer = None
        self._saved_main_cursor = None
        self._saved_main_history_lines = 0

        # DECCKM (Application Cursor Keys) 模式追踪
        self._decckm = False

        # Bracketed Paste (mode 2004) 模式追踪
        self._bracketed_paste = False

        # REP (CSI Pn b) 需要记住最近一次 draw 的图形字符
        self._last_drawn_char = None

        # 鼠标上报 (1000/1002/1003/1006) 与焦点上报 (1004) 追踪：走 set_mode/
        # reset_mode 钩子，pyte 的解析器天然跨 feed 块，不会因序列被块边界
        # 拆开而漏掉（以前 widget 用块内子串扫描）。_tracked_mode_gen 每次变化
        # 自增，widget 据此判断是否要把值同步到自己的属性上。
        self._mouse_mode = False
        self._active_mouse_modes = set()
        self._focus_report = False
        self._tracked_mode_gen = 0

        # DSR/DA 应答写回进程的出口（widget 注入；None 时静默丢弃）
        self.process_input_writer = None

    def _new_row(self):
        # Keep pyte's per-line reverse-video default without allocating a
        # fresh immutable blank and generic type metadata per history row.
        blank = _REVERSE_BLANK if pyte.modes.DECSCNM in self.mode else _PLAIN_CELLS[" "]
        return StaticDefaultDict(blank)

    def select_graphic_rendition(self, *attrs, **kwargs):
        # 移除 private 参数（新版 pyte 会传递，但基类不支持）
        kwargs.pop('private', None)
        return super().select_graphic_rendition(*attrs, **kwargs)

    # ------ 备用屏幕缓冲区 ------

    def set_mode(self, *modes, **kwargs):
        """拦截 private mode 设置，处理备用屏幕切换和 DECCKM"""
        if kwargs.get('private'):
            if not self._in_alt_screen and (self._ALT_SCREEN_MODES & set(modes)):
                self._enter_alt_screen(save_cursor=(1049 in modes))
            # DECCKM (mode 1): 应用光标键模式
            if 1 in modes:
                self._decckm = True
            # Bracketed Paste (mode 2004)
            if 2004 in modes:
                self._bracketed_paste = True
                # zsh may finish its first prompt at the old width after
                # WINCH. Its immediate redraw then sends no cursor-up.
                if self._startup_resize and not self._in_alt_screen:
                    y = self.cursor.y
                    while y and self.is_soft_wrapped(self.buffer[y - 1]):
                        y -= 1
                    if y < self.cursor.y:
                        prefix = ''.join(self.buffer[y][x].data for x in range(min(16, self.columns))).rstrip()
                        if len(prefix) >= 12:
                            self._resize_redraw = _ResizeRedraw(
                                {0: (y, prefix)}, self.cursor.y, self.cursor.y, {})
                self._startup_resize = False
            self._track_private_modes(modes, True)
        super().set_mode(*modes, **kwargs)
        if self._conpty_resize == "positioned":
            # ConPTY may queue several screen sizes before the next read.
            # Only a completed repaint can start another adjacent frame.
            self._conpty_resize = "waiting" if kwargs.get("private") and modes == (25,) else None

    def reset_mode(self, *modes, **kwargs):
        """拦截 private mode 重置，处理备用屏幕退出和 DECCKM"""
        if kwargs.get('private'):
            if self._in_alt_screen and (self._ALT_SCREEN_MODES & set(modes)):
                self._leave_alt_screen(restore_cursor=(1049 in modes))
            # DECCKM (mode 1): 关闭应用光标键模式
            if 1 in modes:
                self._decckm = False
            # Bracketed Paste (mode 2004)
            if 2004 in modes:
                self._bracketed_paste = False
                self._readline_origin = None
            self._track_private_modes(modes, False)
        super().reset_mode(*modes, **kwargs)
        if self._conpty_resize == "waiting":
            self._conpty_resize = "hidden" if kwargs.get("private") and modes == (25,) else None

    def cursor_position(self, line=None, column=None):
        if self._conpty_resize == "hidden" and (line or 1) == (column or 1) == 1:
            self._conpty_resize = "painting"
        elif self._conpty_resize == "padding":
            self._conpty_resize = "positioned"
        else:
            self._conpty_resize = None
        if self.margins and pyte.modes.DECOM in self.mode:
            line = min(line or 1, self.margins.bottom - self.margins.top + 1)
        super().cursor_position(line, column)

    def cursor_to_line(self, line=None):
        # pyte assumes origin mode always has explicit margins, even after CSI r.
        self.cursor.y = (line or 1) - 1
        if self.margins and pyte.modes.DECOM in self.mode:
            self.cursor.y += self.margins.top
        self.ensure_vbounds()

    def set_margins(self, top=None, bottom=None):
        # pyte calls without arguments during resize. The parser passes 0
        # for a missing CSI parameter, which also needs to home the cursor.
        if top is None and bottom is None:
            self.margins = None
            return
        top, bottom = top or 1, bottom or self.lines
        if top == 1 and bottom == self.lines:
            self.margins = None
            self.cursor_position()
        else:
            super().set_margins(top, bottom)

    _MOUSE_MODES = frozenset({1000, 1002, 1003, 1006})

    def _track_private_modes(self, modes, on: bool):
        """记录鼠标上报 / 焦点上报开关（任一变化让 _tracked_mode_gen 自增）。"""
        changed = False
        if self._MOUSE_MODES & set(modes):
            # Mouse tracking can stop and restart while SGR encoding stays on.
            if not on:
                self._phone_mouse_scope = None
            if on:
                self._active_mouse_modes.update(self._MOUSE_MODES & set(modes))
            else:
                self._active_mouse_modes.difference_update(modes)
            mouse_mode = bool(self._active_mouse_modes)
            if self._mouse_mode != mouse_mode:
                self._mouse_mode = mouse_mode
                changed = True
        if 1004 in modes:
            if self._focus_report != on:
                self._focus_report = on
                changed = True
        if changed:
            self._tracked_mode_gen += 1

    # ------ 终端查询应答（DSR / DA）------
    # pyte 解析到 CSI n / CSI c 时调用下面两个钩子，钩子经 write_process_input
    # 写回进程。查询序列被读取块边界拆开时 pyte 仍能正确拼出，以前 widget 在块内
    # 找 '\x1b[6n' 子串会漏掉。

    def write_process_input(self, data: str) -> None:
        writer = self.process_input_writer
        if writer is not None:
            writer(data)

    def report_device_attributes(self, mode=0, **kwargs):
        # 沿用原有应答格式（VT220 兼容）而不是 pyte 默认的 \x1b[?6c
        if mode == 0 and not kwargs.get('private'):
            self.write_process_input('\x1b[?62;c')

    def report_device_status(self, mode=0, **kwargs):
        if mode == 5:
            self.write_process_input('\x1b[0n')
        elif mode == 6:
            # 光标位置：按查询点之前已上屏的内容作答（钩子在流内原位触发）
            y = self.cursor.y + 1
            x = self.cursor.x + 1
            prefix = '?' if kwargs.get('private') else ''   # DECXCPR
            self.write_process_input(f'\x1b[{prefix}{y};{x}R')

    def _enter_alt_screen(self, save_cursor=True):
        """进入备用屏幕：保存主缓冲区，创建空的备用缓冲区"""
        self.graphics.clear()
        import copy
        # 保存主屏幕的缓冲区和光标。
        # pyte 的 Char 是 immutable namedtuple，行级浅拷贝即可完全隔离，
        # 无需 deepcopy（deepcopy 会递归复制每个 Char，大屏幕下非常慢）。
        # copy.copy 能保留容器类型及其默认值行为：
        # - 外层 defaultdict 保留 default_factory
        # - 每行 StaticDefaultDict 保留 .default（缺失列返回 default_char）
        saved = copy.copy(self.buffer)
        for row_idx in list(saved):
            orig = saved[row_idx]
            row_copy = copy.copy(orig)
            saved[row_idx] = row_copy
            # 软换行标记挂在行对象上：copy.copy 会连 __dict__ 一起浅拷贝（与
            # .default 同理），拷贝自动带上标记；原行对象随后被 clear 用作备用
            # 屏幕行，必须清掉它的标记（备用屏幕期间 resize 只保留 alt 行自身标记）。
            if getattr(orig, 'soft_wrapped', False):
                row_copy.soft_wrapped = True
                orig.soft_wrapped = False
        self._saved_main_buffer = saved
        self._saved_main_history_lines = self._total_history_lines
        if save_cursor:
            self._saved_main_cursor = copy.copy(self.cursor)
        # The shell defaults to LF+CR for plain output. Full-screen clients
        # use LF for vertical movement at a fixed column (e.g. pane erasure).
        self._saved_main_lnm = pyte.modes.LNM in self.mode
        self.mode.discard(pyte.modes.LNM)
        # Several switches can land in one frame. The final screen mode
        # alone cannot tell the renderer that every row was replaced.
        self.dirty.update(range(self.lines))
        self._phone_alt_id = None  # Invalidate delayed wheel requests on each TUI entry.
        self._in_alt_screen = True
        self.hyperlink = ''
        # 清空当前缓冲区作为备用屏幕
        for row in range(self.lines):
            self.buffer[row].clear()
        self.cursor.x = 0
        self.cursor.y = 0

    def _leave_alt_screen(self, restore_cursor=True):
        """退出备用屏幕：恢复主缓冲区"""
        self.graphics.clear()
        if self._saved_main_buffer is not None:
            # 备用屏幕行对象连同其软换行标记一起废弃
            self.buffer = self._saved_main_buffer
            self._total_history_lines = self._saved_main_history_lines
            if restore_cursor and self._saved_main_cursor is not None:
                self.cursor.x = self._saved_main_cursor.x
                self.cursor.y = self._saved_main_cursor.y
            # 防御：备用屏幕期间若发生过 resize，光标可能落在新屏幕之外，强制夹紧
            self.cursor.y = max(0, min(self.cursor.y, self.lines - 1))
            self.cursor.x = max(0, min(self.cursor.x, self.columns - 1))
            self._saved_main_buffer = None
            self._saved_main_cursor = None
        # 备用屏幕上 RI 等操作不该往 history.bottom 塞行；这里再兜底清空，确保 TUI 内容绝不并进主屏 reflow。
        self.history.bottom.clear()
        if self._saved_main_lnm:
            self.mode.add(pyte.modes.LNM)
        else:
            self.mode.discard(pyte.modes.LNM)
        self.dirty.update(range(self.lines))
        self._in_alt_screen = False
        self.hyperlink = ''

    def resize(self, lines=None, columns=None):
        """重写 resize：完整 reflow（重排），对齐 iTerm2 行为。

        pyte 原生 resize 在列数变小时 line.pop(x) 永久删除超宽内容（拉宽后丢失），
        行数变化时只在底部加空行/从顶部删行、不与历史交互。这里改为：

        · 主屏路径：history.top + 屏幕缓冲区按软换行标记拼成逻辑行，按新宽度
          重新折行；行数变化时内容在屏幕与历史之间迁移（变矮把顶部行推入历史，
          变高从历史拉回）；光标跟随其逻辑位置。
        · 备用屏幕路径：备用屏幕本身不 reflow（TUI 收到 SIGWINCH 会自己整屏
          重画），沿用 pyte 原生 resize；但被保存的主屏缓冲区 + 历史按上述逻辑
          重排，退出 TUI 时才能按新宽度恢复完整内容。
        """
        new_lines = lines if lines is not None else self.lines
        new_columns = columns if columns is not None else self.columns
        if new_lines == self.lines and new_columns == self.columns:
            return
        self._phone_frame_token = None
        # A resize invalidates cell positions, but the sender can still finish
        # the current PNG and place it again by ID without retransmitting it.
        self.graphics.clear_placements(keep_transfer=True)

        if self._in_alt_screen:
            if self._saved_main_buffer is not None:
                self._reflow_main_screen(new_lines, new_columns,
                                         self._saved_main_buffer,
                                         self._saved_main_cursor)
                self._saved_main_history_lines = self._total_history_lines
            self._resize_alt_grid(new_lines, new_columns)
            return

        redraw = self._reflow_main_screen(new_lines, new_columns, self.buffer, self.cursor)
        self.lines = new_lines
        self.columns = new_columns
        self.dirty.update(range(new_lines))
        # 与 pyte 原生 resize 一致：滚动边距复位为整屏
        self.set_margins()
        self._resize_redraw = redraw
        self._conpty_resize = "waiting" if sys.platform == "win32" else None
        self._startup_resize = not self._bracketed_paste
        self._readline_origin = None
        self._readline_tail = None

    def _resize_alt_grid(self, new_lines, new_columns):
        # pyte shrinks by deleting from row zero. Old margins can
        # block the delete or leave rows beyond the new screen.
        self._phone_frame_token = None
        self.margins = None
        shrinking = new_columns < self.columns
        super().resize(new_lines, new_columns)
        if shrinking:
            for line in self.buffer.values():
                self._clip_wide_tail(line)
        self.ensure_vbounds()
        self.ensure_hbounds()

    def prepare_alt_resize(self, lines, columns):
        """Reflow the saved shell off-thread, leaving the live TUI at the PTY size."""
        saved = self._saved_main_buffer
        history = self.history
        # Only container membership and the cursor change. Reflow reuses
        # unchanged rows and allocates new ones for changed wrap boundaries.
        work = copy(self)
        work.history = history._replace(top=history.top.copy(), bottom=history.bottom.copy())
        buffer = copy(saved)
        cursor = copy(self._saved_main_cursor)
        work._reflow_main_screen(lines, columns, buffer, cursor)

        def commit(rows, cols):
            # A superseded shrink must never clip the live grid. Returning
            # to the original size will not cause the PTY to send SIGWINCH.
            if ((rows, cols) != (lines, columns) or not self._in_alt_screen
                    or saved is not self._saved_main_buffer or history is not self.history):
                return
            self.history = work.history
            self._saved_main_buffer = buffer
            self._saved_main_cursor = cursor
            self._saved_main_history_lines = self._total_history_lines = work._total_history_lines
            self.graphics.clear_placements(keep_transfer=True)
            self._resize_alt_grid(lines, columns)

        return commit

    def _reflow_main_screen(self, new_lines, new_columns, buffer, cursor):
        """按新尺寸重排主屏状态：history.top + buffer + 软换行标记 + 光标。

        buffer/cursor 既可以是当前活动的主屏状态（普通 resize），也可以是进入
        备用屏幕时保存的 _saved_main_buffer/_saved_main_cursor（TUI 期间 resize，
        此时 history 同样属于主屏，一并重排）。本方法不修改 self.lines/columns。
        """
        old_lines, old_columns = self.lines, self.columns
        history = self.history

        # history.bottom（向下分页缓冲）：本应用从不使用 pyte 的 prev/next_page，
        # 正常情况下恒空。防御：若非空，视为「屏幕下方的内容」并入重排，
        # 并把分页位置归位到底部。
        bottom_rows = list(history.bottom)
        if bottom_rows:
            history.bottom.clear()
            self.history = history = history._replace(position=history.size)

        htop = list(history.top)

        # 屏幕缓冲区只取到「最后有内容的行」与光标行的较大者，光标以下的纯空行
        # 丢弃（否则变矮时这些空行会把真实内容顶进历史）。
        last_content = -1
        for y in range(old_lines):
            line = buffer.get(y)
            if line and any(not _cell_is_blank(c) for c in line.values()):
                last_content = y
        keep = last_content + 1
        if cursor is not None:
            keep = max(keep, min(cursor.y, old_lines - 1) + 1)

        src_lines = htop + [buffer.get(y) for y in range(keep)] + bottom_rows

        # 行对象（稀疏 dict）直接传给纯函数（按需惰性转换，免去为快路径行做
        # 提取的开销）；快路径透传会原样返回同一对象，复用原行容器。
        rows = [line if line else [] for line in src_lines]
        flags = [line is not None and getattr(line, 'soft_wrapped', False)
                 for line in src_lines]

        default_char = self.default_char
        new_rows, new_soft, row_map = reflow_rows(
            rows, flags, new_columns, old_columns, default_char=default_char,
            defer_dense=new_columns < old_columns)

        # Preserve absolute row-map indexes but only materialize rows
        # which fit in the bounded scrollback and the new viewport.
        line_objs = new_rows
        screen_n = min(len(line_objs), new_lines)
        hist_n = len(line_objs) - screen_n
        first_kept = max(0, hist_n - history.size)
        for idx in range(first_kept, len(line_objs)):
            cells = line_objs[idx]
            if not isinstance(cells, StaticDefaultDict):
                line = StaticDefaultDict(default_char)
                line.update(cells)
                line_objs[idx] = line
            line_objs[idx].soft_wrapped = bool(new_soft[idx])

        old_hist_len = len(htop)
        history.top.clear()
        history.top.extend(line_objs[first_kept:hist_n])
        # 累计计数按实际历史行数差额修正，保证渲染端滚动锚点（按差值补偿）不跳
        self._total_history_lines += len(history.top) - old_hist_len

        buffer.clear()
        for k in range(screen_n):
            buffer[k] = line_objs[hist_n + k]

        # 光标按逻辑位置重定位，clamp 到新屏幕内（x 允许 == columns：
        # 与 pyte draw 写满整行后的「待换行」状态一致）
        if cursor is not None and keep > 0:
            cy = min(max(cursor.y, 0), keep - 1)
            new_idx, new_x = map_reflow_position(
                row_map, old_hist_len + cy, cursor.x)
            cursor.y = max(0, min(new_idx - hist_n, new_lines - 1))
            cursor.x = max(0, min(new_x, new_columns))

        if self._in_alt_screen or cursor is None or not keep or bottom_rows:
            return
        old, new = row_map
        idx = old_hist_len + cy
        if old[idx][0] != old[-1][0]:
            return  # Other output below the active logical line.
        # Readline and zsh can emit CRLF at a prompt boundary. Don't merge
        # hard breaks. Map possible redraw origins by the number of cursor-up
        # steps the shell sends in the OLD grid, then verify the text on draw.
        anchors = {}
        forced_breaks = {}
        logical = old[idx][0]
        # A short pane can push even the first hard-broken segment of the
        # active prompt into history. Only follow the verified row object,
        # never search unrelated scrollback for matching text.
        prompt_row = None
        if self._readline_origin is not None:
            prompt_row = next((i for i in range(idx, max(-1, old_hist_len - 65), -1)
                               if src_lines[i] is self._readline_origin), None)
        while logical >= 0:
            first = bisect.bisect_left(new, (logical, 0))
            start = first - hist_n
            if start < -len(history.top):
                break
            origin = bisect.bisect_left(old, (logical, 0))
            up = idx - origin
            breaks = old[idx][0] - logical
            forced = 0 < breaks < up
            known = origin == prompt_row
            # Even if the origin stays put, a changed height can trigger a
            # fresh coloured redraw with a different set of forced breaks.
            if start != cursor.y - up or forced or known or breaks <= 1:
                row = line_objs[first]
                prefix = ''.join(row[x].data for x in range(min(16, new_columns))).rstrip()
                if prefix.strip():
                    if start != cursor.y - up or len(prefix) >= 12:
                        anchors[up] = (start, prefix)
                    # Readline sometimes counts only its explicit CRLFs
                    # when the PTY also auto-wrapped the intervening text.
                    # With coloured prompts, some breaks are implicit and
                    # Readline may also count a pending wrap at the margin.
                    # Only widen the range for the same verified prompt row.
                    if known and len(prefix) >= 12:
                        for steps in range(breaks, up + 2):
                            forced_breaks[steps] = (start, prefix)
                    if forced and len(prefix) >= 12:
                        forced_breaks[breaks] = (start, prefix)
            if known:
                break
            if origin <= old_hist_len or start <= 0:
                if prompt_row is None or prompt_row >= origin:
                    break
                logical = old[prompt_row][0]
                continue
            logical -= 1
        if anchors or forced_breaks:
            return _ResizeRedraw(anchors, screen_n - 1, cursor.y, forced_breaks)

    # Older Readline versions may put a wrap *inside* a colour sequence:
    # CRLF CR or CR plus a repeat of the last byte. Move only such breaks
    # out of SGR, never out of general CSI or cursor-positioning commands.
    _SPLIT_SGR = re.compile(
        r'\x1b(?:\r\n\r|\r\x1b)\[[0-9;]{0,64}m|'
        r'\x1b\[(?:\r\n\r|\r\[)[0-9;]{0,64}m|'
        r'\x1b\[[0-9;]{0,64}([0-9;])(?:\r\n\r|\r\1)[0-9;]{0,64}m')
    _INCOMPLETE_SGR = re.compile(
        r'\x1b(?:\r(?:\n(?:\r(?:\[[0-9;]{0,64})?)?)?|\[\r\[[0-9;]{0,64})\Z')

    def repair_readline_sgr(self, text):
        if self._sgr_fragment:
            text = self._sgr_fragment + text
            self._sgr_fragment = ""
        redraw = self._resize_redraw
        if self._readline_tail is None and not (
                redraw and (redraw.readline or text.startswith('\r\x1b[K'))):
            return text
        if '\r' not in text or '\x1b' not in text:
            return text
        # The normal escape framer treats ESC CR and CSI CR [ as complete.
        # Retain just the ambiguous suffix across PTY reads.
        pending = self._INCOMPLETE_SGR.search(text, max(0, len(text) - 70))
        if pending:
            self._sgr_fragment = pending[0]
            text = text[:pending.start()]
        return self._SPLIT_SGR.sub(
            lambda m: '\r\n\r' + re.sub(r'\r\n\r|\r.', '', m[0]), text)

    # A shared phone frame holds only this identity, never a reference back
    # to the screen. Invalidate during parsing, before queued GUI signals.
    _phone_frame_token = None

    def phone_frame_token(self):
        if self._phone_frame_token is None:
            self._phone_frame_token = object()
        return self._phone_frame_token

    def before_event(self, event):
        self._phone_frame_token = None
        super().before_event(event)
        if self._conpty_resize is not None:
            if ((self._conpty_resize == "waiting" and event != "reset_mode") or
                    (self._conpty_resize == "positioned" and event != "set_mode") or
                    (self._conpty_resize == "hidden" and event != "cursor_position") or
                    (self._conpty_resize in ("painting", "padding") and event in ("set_mode", "reset_mode"))):
                self._conpty_resize = None
            elif self._conpty_resize == "padding" and event == "draw":
                self._conpty_resize = "painting"
        tail = self._readline_tail
        if tail is None and event == 'linefeed' and not self._in_draw:
            self._readline_origin = None
        if tail is not None and not self._in_draw:
            if event == 'carriage_return':
                x = self.cursor.x
                tail.column = 0 if tail.after_sgr else x
                tail.repeat = 'm' if tail.after_sgr else (
                    self.buffer[self.cursor.y][x - 1].data if x else '')
            elif event == 'linefeed' and not tail.remaining:
                self._readline_tail = None
            elif event not in ('draw', 'select_graphic_rendition', 'linefeed', 'index', 'cursor_down'):
                self._readline_tail = None
            tail.after_sgr = event == 'select_graphic_rendition'
            tail.coloured |= tail.after_sgr
        redraw = self._resize_redraw
        if redraw is None:
            return
        # A shell still counts rows at the OLD width when it receives WINCH.
        # Follow parsed events so split reads, SGR and different CSI encodings
        # don't change whether we recognise the initial CR / erase / redraw.
        if event == 'select_graphic_rendition':
            redraw.coloured = True
        if redraw.matched and event not in ('draw', 'select_graphic_rendition'):
            self._resize_redraw = None
        elif event == 'carriage_return':
            redraw.started = True
        elif event != 'cursor_up':
            if not redraw.started or event not in (
                    'erase_in_line', 'erase_in_display', 'select_graphic_rendition', 'draw'):
                self._resize_redraw = None

    def cursor_up(self, count=None):
        if self._resize_redraw is not None:
            self._resize_redraw.up += count or 1
        # Outside the region, moving away from it must never jump back in.
        top = self.margins.top if self.margins and self.cursor.y >= self.margins.top else 0
        self.cursor.y = max(top, self.cursor.y - (count or 1))

    def cursor_down(self, count=None):
        bottom = self.lines - 1
        if self.margins and self.cursor.y <= self.margins.bottom:
            bottom = self.margins.bottom
        self.cursor.y = min(bottom, self.cursor.y + (count or 1))

    def _save_resize_rows(self, how):
        redraw = self._resize_redraw
        if redraw is None:
            return
        if how or self.cursor.x or redraw.up > max(redraw.anchors.keys() | redraw.forced_breaks.keys()):
            self._resize_redraw = None
            return
        if not redraw.erased and redraw.readline:
            # Verify continuation characters against the pre-erase text.
            # Hard breaks may have padding, so compare the non-space glyphs.
            starts = (row for candidates in (redraw.anchors, redraw.forced_breaks)
                      for row, _ in candidates.values())
            first = max(-min(64, len(self.history.top)), min(starts))
            rows = (self.history.top[y] if y < 0 else self.buffer.get(y)
                    for y in range(first, redraw.end + 1))
            redraw.previous = ''.join(row[x].data for row in rows if row
                                      for x in sorted(row) if row[x].data.strip())
        redraw.erased = True
        # Widening: a shell may erase earlier output before drawing anything.
        for y in range(self.cursor.y, redraw.cursor_start):
            if y in redraw.saved:
                break
            redraw.saved[y] = copy(self.buffer[y])

    def _repair_cell_edge(self, x):
        """Keep a wide lead outside an edit if its second cell is still free."""
        line = self.buffer.get(self.cursor.y)
        if not line or not 0 <= x < self.columns:
            return
        if x and _cell_width(line[x - 1].data) == 2:
            if line[x].data in ('', ' '):
                line[x] = line[x - 1]._replace(data='')
            else:
                line[x - 1] = self.default_char
        elif line[x].data == '':
            line[x] = self.default_char

    def erase_characters(self, count=None):
        super().erase_characters(count)
        self._repair_cell_edge(self.cursor.x)
        self._repair_cell_edge(self.cursor.x + (count or 1))

    def delete_characters(self, count=None):
        super().delete_characters(count)
        self._repair_cell_edge(self.cursor.x)

    def insert_characters(self, count=None):
        super().insert_characters(count)
        self._repair_cell_edge(self.cursor.x)
        self._repair_cell_edge(self.cursor.x + (count or 1))
        # pyte may shift a cell one past the right edge.
        line = self.buffer[self.cursor.y]
        line.pop(self.columns, None)
        self._clip_wide_tail(line)

    def _clip_wide_tail(self, line):
        # A full-screen app may only repaint newly exposed columns on grow.
        if _cell_width(line[self.columns - 1].data) == 2:
            line.pop(self.columns - 1, None)

    def erase_in_line(self, how=0, *args, **kwargs):
        if self._conpty_resize == "painting" and not how and self.cursor.x == 0:
            self._conpty_resize = "padding"
        if self._resize_redraw is not None:
            self._resize_redraw.readline = True
        self._save_resize_rows(how)
        super().erase_in_line(how, *args, **kwargs)
        if how in (0, 1):
            self._repair_cell_edge(self.cursor.x + how)

    def _finish_resize_redraw(self, text):
        redraw, self._resize_redraw = self._resize_redraw, None
        if not redraw.erased or not text:
            return
        # Keep partial matches on the physical row until the whole prefix
        # matches. A split read or a colour change may leave just one glyph.
        sample = redraw.matched + text[:16]
        for candidates in (redraw.anchors, redraw.forced_breaks):
            if redraw.up not in candidates:
                continue
            start, prefix = candidates[redraw.up]
            if sample.startswith(prefix):
                break
            if prefix.startswith(sample):
                if self.cursor.y < start and self.cursor.y not in redraw.saved:
                    redraw.saved[self.cursor.y] = copy(self.buffer[self.cursor.y])
                redraw.matched = sample
                self._resize_redraw = redraw
                return
        else:
            return
        if -start > len(self.history.top):
            return
        row = self.buffer[self.cursor.y]
        partial = {x: row[x] for x in range(self.cursor.x)}
        # Narrowing: go back to the logical start, including any prefix
        # pushed into scrollback. Only the shell's own redraw replaces it.
        for y, saved in redraw.saved.items():
            if y < start:
                self.buffer[y] = saved
                self.dirty.add(y)
        for _ in range(-start):
            self.history.top.pop()
            self._total_history_lines -= 1
        self.cursor.y = max(0, start)
        for y in range(self.cursor.y, redraw.end + 1):
            self.buffer.pop(y, None)
            self.dirty.add(y)
        self.buffer[self.cursor.y].update(partial)
        if redraw.readline and len(prefix) >= 12:
            self._readline_origin = self.buffer[self.cursor.y]
            key = prefix.replace(' ', '')
            offset = redraw.previous.rfind(key)
            if offset >= 0:
                offset += len(redraw.matched.replace(' ', ''))
                self._readline_tail = _ReadlineContinuation(redraw.previous[offset:], coloured=redraw.coloured)

    # ------ 原有功能 ------

    def _codex_status_update(self, y, previous, current):
        """Codex can resolve its model/effort after its idle prompt is visible."""
        if y < self.lines - 4 or not previous or not self._in_alt_screen:
            return False
        def row_text(row):
            return ''.join(row.get(x, ' ') for x in range(max(row) + 1)).strip()
        old, new = row_text(previous), row_text(current)
        if not all(text.lower().startswith('gpt-') and ' · ' in text
                   for text in (old, new)):
            return False
        return any(any(cell.data == '›' for cell in self.buffer.get(r, {}).values())
                   for r in range(max(0, y - 4), y))

    def _codex_composer_animation(self, y, previous, current):
        """Ignore braille particles around Codex's empty input prompt."""
        if not self._in_alt_screen:
            return False
        previous = previous or {}
        for x in previous.keys() | current.keys():
            old, new = previous.get(x, ''), current.get(x, '')
            if old != new and any(ch and not ('\u2800' <= ch <= '\u28ff') for ch in (old, new)):
                return False
        for r in range(max(0, y - 1), min(self.lines, y + 2)):
            cells = self.buffer.get(r, {})
            if not any(cell.data == '›' for cell in cells.values()):
                continue
            text = ''.join(cells[x].data if x in cells else ' '
                           for x in range(max(cells) + 1))
            plain = ''.join(' ' if '\u2800' <= ch <= '\u28ff' else ch for ch in text)
            if plain.strip() == '› Ask Codex to do anything':
                return True
        return False

    def consume_text_activity(self, dirty_rows, scrolled):
        """Compare written text, ignoring cursor, style and same-content repaints."""
        # A TUI may send the erase and the repaint in separate PTY reads.
        # Keep the last text baseline through cursor-only and erase-only reads.
        if not self._drew_text:
            return False
        changed = False
        for y in dirty_rows:
            cells = self.buffer.get(y)
            row = ({x: cell.data for x, cell in cells.items() if cell.data.strip()}
                   if cells else {})
            if row:
                previous = self._activity_rows.get(y)
                if (row != previous and not self._codex_status_update(y, previous, row)
                        and not self._codex_composer_animation(y, previous, row)):
                    changed = True
                self._activity_rows[y] = row
            else:
                self._activity_rows.pop(y, None)
        return changed or scrolled

    @property
    def display(self):
        # Empty continuation cells already contribute zero characters.
        # pyte instead infers their position from the first code point,
        # which fails for emoji presentation sequences and partial erases.
        return [''.join(line[x].data for x in range(self.columns))
                for line in (self.buffer[y] for y in range(self.lines))]

    def _append_mark(self, mark):
        # Extend the lead cell even when a selector arrives in a later read
        # or the cursor is waiting to wrap at the right margin.
        x = self.cursor.x
        if not x:
            return
        line = self.buffer[self.cursor.y]
        col = x - 1
        if not line[col].data and col:
            col -= 1
        cell = line[col]
        # Bound storage and normalization work for repeated combining marks.
        if not cell.data or len(cell.data) >= 32:
            return
        text = unicodedata.normalize("NFC", cell.data + mark)
        if mark == '\ufe0f' and x == col + 1 and wcswidth(text) == 2:
            if x == self.columns and self.columns > 1 and pyte.modes.DECAWM in self.mode:
                line.pop(col, None)
                self._in_draw = True
                try:
                    self.carriage_return()
                    self.linefeed()
                finally:
                    self._in_draw = False
                line = self.buffer[self.cursor.y]
                col, x = 0, 1
            if x < self.columns:
                line[x] = cell._replace(data='')
                self.cursor.x = x + 1
                if self.cursor.x < self.columns and line[self.cursor.x].data == '':
                    line[self.cursor.x] = self.default_char
        line[col] = cell._replace(data=text)
        self.dirty.add(self.cursor.y)

    def draw(self, *chars):
        # pyte stops at unhandled zero-width characters, dropping all later
        # text in that read. Pass only advancing runs to its painter.
        data = ''.join(chars)
        if data.isascii():
            self._draw_run(data)
            return
        start = 0
        for i, char in enumerate(data):
            width = wcwidth(char)
            if width > 0:
                continue
            if start < i:
                self._draw_run(data[start:i])
            if width == 0:
                self._append_mark(char)
            start = i + 1
        if start < len(data):
            self._draw_run(data[start:])

    def _draw_run(self, data):
        if self._resize_redraw is not None:
            self._finish_resize_redraw(data)
        if self._readline_tail is not None:
            data = self._readline_tail.draw(self, data)
        if not self._drew_text:
            self._drew_text = bool(data.strip())
        self._in_draw = True
        attrs = self.cursor.attrs
        try:
            if self.hyperlink:
                self.cursor.attrs = LinkedChar(*attrs, self.hyperlink)
            if data:
                self._last_drawn_char = data[-1]
            # A wide glyph occupies a lead cell and an empty continuation.
            # Only the two edges of a replacement can split an old pair.
            x = self.cursor.x
            if x and data and not (x == self.columns - 1 and wcwidth(data[0]) == 2
                                   and pyte.modes.DECAWM in self.mode):
                line = self.buffer.get(self.cursor.y)
                if line and x < self.columns and line[x].data == '':
                    line[x - 1] = self.default_char
            if (not data.isascii() and self.columns > 1 and pyte.modes.DECAWM in self.mode
                    and self.cursor.x + 2 * len(data) > self.columns):
                # pyte otherwise writes half a wide glyph in the final cell.
                # Wrap before it so the shell and the screen agree on rows.
                x, start = self.cursor.x, 0
                for i, char in enumerate(data):
                    width = max(0, wcwidth(char))
                    if x == self.columns:
                        x = 0
                    if width == 2 and x == self.columns - 1:
                        if start < i:
                            self._draw_cells(data[start:i])
                        self.carriage_return()
                        self.linefeed()
                        start, x = i, 0
                    x += width
                data = data[start:]
            self._draw_cells(data)
        finally:
            self.cursor.attrs = attrs
            self._in_draw = False

    def _write_run(self, data):
        """Reuse immutable cells for advancing text in the normal character set."""
        cursor = self.cursor
        attrs = cursor.attrs
        if (type(attrs) is not Char or pyte.modes.IRM in self.mode
                or (self.g1_charset if self.charset else self.g0_charset) is not pyte.charsets.LAT1_MAP
                or self.columns <= 0 or not 0 <= cursor.x <= self.columns):
            return False
        x = cursor.x
        if data.isascii():
            if not data.isprintable() or (x + len(data) > self.columns and pyte.modes.DECAWM not in self.mode):
                return False
            cells = _ascii_cells(attrs)
            start = 0
            while start < len(data):
                if cursor.x == self.columns:
                    self.dirty.add(cursor.y)
                    self.carriage_return()
                    self.linefeed()
                end = min(len(data), start + self.columns - cursor.x)
                line = self.buffer[cursor.y]
                for col, char in enumerate(data[start:end], cursor.x):
                    cell = cells.get(char)
                    if cell is None:
                        cells[char] = cell = attrs._replace(data=char)
                    line[col] = cell
                cursor.x += end - start
                start = end
        else:
            # draw() excluded zero-width marks. _draw_run already wraps
            # before any wide glyph that would straddle the right margin.
            if self.columns < 2 or pyte.modes.DECAWM not in self.mode:
                return False
            line = self.buffer[cursor.y]
            for char in data:
                if x == self.columns:
                    cursor.x = x
                    self.dirty.add(cursor.y)
                    self.carriage_return()
                    self.linefeed()
                    x = cursor.x
                    line = self.buffer[cursor.y]
                line[x] = _glyph_cell(attrs, char)
                if wcwidth(char) == 2:
                    x += 1
                    line[x] = _glyph_cell(attrs, "")
                x += 1
            cursor.x = x
        self.dirty.add(cursor.y)
        return True

    def _draw_cells(self, data):
        # Repair the end of each physical run before a pre-wrap can move
        # the cursor or scroll the damaged row into history.
        if not self._write_run(data):
            self._used_fallback_draw = True
            super().draw(data)
        x = self.cursor.x
        if 0 < x < self.columns:
            line = self.buffer.get(self.cursor.y)
            if line and line[x].data == '' and _cell_width(line[x - 1].data) != 2:
                line[x] = self.default_char

    def repeat(self, count=1, *args, **kwargs):
        """REP (CSI Pn b): 将上一个图形字符重复 N 次。"""
        if self._last_drawn_char is None:
            return
        try:
            n = int(count) if count else 1
        except (TypeError, ValueError):
            n = 1
        # 防御性上限：避免恶意/错误序列写爆一整行
        n = max(1, min(n, self.columns))
        self.draw(self._last_drawn_char * n)

    def linefeed(self):
        if not self._in_draw:
            # 显式换行(\n)：确保当前行不被标记为软换行
            line = self.buffer.get(self.cursor.y)
            if line is not None and getattr(line, 'soft_wrapped', False):
                line.soft_wrapped = False
        super().linefeed()

    def scroll_up(self, count=1, *extra, private=False):
        # Private graphics queries and multi-parameter commands share CSI S/T.
        if not private and not extra:
            self._scroll_region(count or 1)

    def scroll_down(self, count=1, *extra, private=False):
        if not private and not extra:
            self._scroll_region(-(count or 1))

    def insert_lines(self, count=None):
        self._edit_lines(-(count or 1))

    def delete_lines(self, count=None):
        self._edit_lines(count or 1)

    def _edit_lines(self, delta):
        top, bottom = self.margins or (0, self.lines - 1)
        if top <= self.cursor.y <= bottom:
            self._shift_rows(self.cursor.y, bottom, delta)
            self.carriage_return()

    def _scroll_region(self, delta):
        """Scroll the entire region without moving the cursor (SU/SD, IND/RI)."""
        top, bottom = self.margins or (0, self.lines - 1)
        self._shift_rows(top, bottom, delta, save_history=not self._in_alt_screen)

    def _shift_rows(self, top, bottom, delta, *, save_history=False):
        self._phone_frame_token = None  # CSI S/T bypass pyte history hooks.
        count = min(abs(delta), bottom - top + 1)
        if delta > 0:
            if save_history:
                for y in range(top, top + count):
                    line = self.buffer[y]
                    # Normal writes already share immutable cells. Only pyte's
                    # fallback painter can leave a fresh Char for every letter.
                    if self._used_fallback_draw:
                        for column, cell in line.items():
                            plain = _PLAIN_CELLS.get(cell.data)
                            if plain is not None and cell == plain:
                                line[column] = plain
                    self.history.top.append(line)
                self._total_history_lines += count
            targets = range(top, bottom + 1)
            offset = count
        else:
            targets = range(bottom, top - 1, -1)
            offset = -count
        # Move in overlap-safe order. A missing source is a blank row and
        # must also erase the destination. Keep soft wraps and links intact.
        for y in targets:
            source = y + offset
            if top <= source <= bottom and source in self.buffer:
                self.buffer[y] = self.buffer[source]
            else:
                self.buffer.pop(y, None)
        self.dirty.update(targets)

    def index(self):
        """重写以追踪推入历史的行数和软换行状态"""
        bottom = self.margins.bottom if self.margins else self.lines - 1
        # A queued ConPTY repaint (hide cursor, home, paint, position,
        # show cursor) may still target the previous width. Extra wraps
        # during that repaint must not push copies into scrollback.
        if self._conpty_resize == "padding" and self.cursor.y == bottom and not self._in_draw:
            return
        if self._in_draw:
            self.buffer[self.cursor.y].soft_wrapped = True
        if self.cursor.y == bottom:
            self._scroll_region(1)
        else:
            self.cursor_down()

    def reverse_index(self):
        # Discard displaced rows instead of populating pyte's history.bottom,
        # which would leak TUI rows into the main buffer during reflow.
        top = self.margins.top if self.margins else 0
        if self.cursor.y == top:
            self._scroll_region(-1)
        else:
            self.cursor_up()

    def erase_in_display(self, how=0, *args, **kwargs):
        self._save_resize_rows(how)
        # 清屏时清理软换行标记。只清当前缓冲区行的标记：清屏不影响历史行，
        # 备用屏幕上的清屏（TUI 启动时的 \x1b[2J 很常见）更不能动主屏/历史的
        # 标记，否则之后 resize reflow 时无法把被折行的主屏长行拼回逻辑行。
        if how == 2 or how == 3:
            for y in range(self.lines):
                line = self.buffer.get(y)
                if line is not None and getattr(line, 'soft_wrapped', False):
                    line.soft_wrapped = False
        super().erase_in_display(how, *args, **kwargs)

    def reset(self):
        # reset() 可能在 __init__ 中被 super().__init__() 调用
        self._conpty_resize = None
        self._resize_redraw = self._readline_tail = self._readline_origin = None
        self._startup_resize = False
        self._sgr_fragment = ''
        self.graphics.clear()
        self.hyperlink = ''
        self._decckm = False
        self._bracketed_paste = False
        if hasattr(self, '_in_draw'):
            self._in_draw = False
        if hasattr(self, '_tracked_mode_gen'):
            # RIS 清掉所有模式（pyte 会清 self.mode），追踪值同步复位
            self._active_mouse_modes.clear()
            if self._mouse_mode or self._focus_report:
                self._mouse_mode = False
                self._focus_report = False
                self._tracked_mode_gen += 1
        if hasattr(self, '_in_alt_screen') and self._in_alt_screen:
            self._in_alt_screen = False
            self._saved_main_buffer = None
            self._saved_main_cursor = None
        if hasattr(self, '_last_drawn_char'):
            self._last_drawn_char = None
        super().reset()

    def clear_scrollback(self):
        """清空回滚历史(scrollback),保留当前可见屏幕。

        只清 history.top/bottom 与历史计数,不动 self.buffer(可见区),所以
        屏幕上看到的内容不变,只是上方可回滚的历史被丢弃、内存随之释放。
        对运行中的终端同样有效(与构造时定死的 maxlen 上限互补)。
        """
        history = getattr(self, 'history', None)
        if history is None:
            return
        history.top.clear()
        history.bottom.clear()
        # position 复位到底部,避免分页状态残留(top/bottom 已被原地清空)
        self.history = history._replace(position=history.size)
        # As with ED 3, retain the cumulative coordinate of the first
        # visible row. Command marks and search results use it as an origin.

    def is_soft_wrapped(self, buffer_line) -> bool:
        """检查指定行是否因自动换行而换行（标记挂在行对象上，见 __init__）"""
        return getattr(buffer_line, 'soft_wrapped', False)
