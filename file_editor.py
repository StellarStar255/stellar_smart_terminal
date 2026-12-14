"""
内置文件编辑器组件
提供在程序内部编辑文件的功能
"""
from array import array
from bisect import bisect_left
from dataclasses import dataclass
from functools import partial
import hashlib
import html
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from urllib.parse import quote
from pathlib import Path

from file_persistence import atomic_writer, file_sha256
from remote_edit import REMOTE_MISSING
from markdown_browser import (MarkdownBrowser, MarkdownImageViewer, PAD, FENCE_LINE, fenced_sections, preview_lines,
                              source_headings, patch_line, mixed_offsets, HeadingPanel)
import app_config
import markdown_assets
import markdown_editing
import markdown_source
from utils import utf16_length
from editor_highlighting import (
    readable_color, code_background, MarkdownHighlighter, SourceHighlighter, _MdCodeHighlighter,
    _shell_rules, _json_rules, _yaml_rules, _js_ts_rules,
    _dockerfile_rules, _makefile_rules, _ini_rules, _python_rules,
)

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPlainTextEdit, QPlainTextDocumentLayout,
    QPushButton, QLabel, QFrame, QMessageBox, QDialog,
    QSplitter, QLineEdit, QTextEdit, QStackedWidget, QScrollArea,
    QSizePolicy, QMenu, QFileDialog, QTabBar, QApplication, QMainWindow, QToolTip,
)
from PyQt6.QtCore import (
    Qt, pyqtSignal, QRect, QSize, QPoint, QFileSystemWatcher, QTimer, QEvent, QUrl,
    QBuffer, QIODevice, QLockFile,
)
from PyQt6.QtGui import (
    QActionGroup, QFont, QFontMetrics, QColor, QTextCharFormat,
    QKeySequence, QPalette, QShortcut, QPainter, QTextCursor, QTextDocument,
    QPixmap, QImage, QImageReader, QCursor, QGuiApplication, QIcon, QWheelEvent,
    QDesktopServices, QTextBlockFormat, QTextFormat, QTextFrameFormat,
    QTextTable, QTextImageFormat, QTextLength,
)


from content_fonts import content_font, default_editor_font


# 支持在编辑器面板里内联预览的图片扩展名
_IMAGE_EXTENSIONS = {
    '.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.tif', '.tiff',
    '.ico', '.icns', '.svg', '.heic', '.heif',
}

# 自动保存（崩溃恢复）：备份目录与写入周期
_AUTOSAVE_DIR = os.path.expanduser("~/.smart_terminal_autosave")
_AUTOSAVE_INTERVAL_MS = 30 * 1000

# 切换文件后再切回来时恢复离开时的视图位置（光标 + 滚动）。
# 模块级共享：同一文件在不同窗格间切换也能延续位置；仅内存态，不落盘。
_VIEW_STATE_REGISTRY: dict = {}
_VIEW_STATE_MAX = 200  # 防无限增长；超限时淘汰最早记录的文件
# Markdown 超过此大小算"大文档"：手动切预览时给沙漏光标。
# 预览渲染是 GUI 线程同步做的：setMarkdown + 六道排版精修 + 代码高亮，
# 全部线性但常数不小（实测 2.3MB/11 万行约 3 秒，慢机器成倍）。
# 用于可选的默认预览上限、大文档忙光标与实时预览防抖。
_MD_AUTO_PREVIEW_MAX_BYTES = 512 * 1024


_MAX_TEXT_FILE_BYTES = 5 * 1024 * 1024


class _EditorFileTooLargeError(OSError):
    def __init__(self, size):
        self.size = size
        super().__init__('File exceeds the editor size limit')


def _read_editor_bytes(path):
    # Reading limit+1 also protects against a file growing after stat().
    with open(path, 'rb') as stream:
        raw = stream.read(_MAX_TEXT_FILE_BYTES + 1)
        if len(raw) > _MAX_TEXT_FILE_BYTES:
            raise _EditorFileTooLargeError(max(len(raw), os.fstat(stream.fileno()).st_size))
        return raw


def _looks_binary(raw: bytes) -> bool:
    """含 NUL 字节即视为二进制（与 git 同款启发式）。

    原先靠「UTF-8 解码失败」拒绝二进制文件；引入 latin-1 兜底后解码永不失败，
    改为显式检测 NUL，保持「二进制文件拒绝打开」的既有行为不退化。
    """
    if not raw:
        return False
    return b'\x00' in raw[:8192]


def _decode_with_fallback(raw: bytes) -> tuple[str, str]:
    """按 utf-8 → utf-8-sig → gb18030 → latin-1 的顺序解码 raw。

    返回 (文本, 编码名)；latin-1 兜底永不失败。带 BOM 的 UTF-8 记作
    utf-8-sig（BOM 不进编辑器缓冲区，保存时按 utf-8-sig 写回以保留 BOM）。

    行尾统一归一为 \\n：QPlainTextEdit 载入时本就把 CRLF/CR 折成 LF，而
    is_modified()/外部改动比对拿 toPlainText()（恒为 LF）对照 _original_content，
    若这里不归一，CRLF 文件（Windows 常见）一打开就被判成"已修改"，进而误弹
    外部改动对话框（离屏测试里会卡死）。保存本就只写 LF，归一与之一致。
    """
    def _norm(text: str) -> str:
        return text.replace('\r\n', '\n').replace('\r', '\n')

    if raw.startswith(b'\xef\xbb\xbf'):
        try:
            return _norm(raw.decode('utf-8-sig')), 'utf-8-sig'
        except UnicodeDecodeError:  # 尝试下一种编码
            pass
    # 注：曾尝试用 charset_normalizer 做"更准"的检测以避免 gb18030/latin-1 误判，
    # 但实测它在短文本上极不可靠（把 GB 编码的中文判成 big5 → 乱码），对以中文
    # 文件为主的场景反而是回归。故维持 utf-8 → gb18030 → latin-1：gb18030 能正确
    # 覆盖中文这一最常见的非 UTF-8 情形，latin-1 兜底永不失败。
    for enc in ('utf-8', 'gb18030'):
        try:
            return _norm(raw.decode(enc)), enc
        except UnicodeDecodeError:
            continue
    return _norm(raw.decode('latin-1')), 'latin-1'


def _detect_eol(raw: bytes) -> str:
    """判断文件原始行尾：CRLF 多于 LF 则为 "\r\n"，否则 "\n"（无换行/平局 → LF）。

    编辑器缓冲区一律 LF（见 _decode_with_fallback），保存时按这里记下的
    行尾写回——否则 Windows 项目 / .bat / autocrlf 仓库里改一行，git diff
    就变成整个文件。
    """
    crlf = raw.count(b'\r\n')
    lf = raw.count(b'\n') - crlf
    return '\r\n' if crlf > lf else '\n'


# AI 补全：文件扩展名 → 语言名（用于给模型的提示词上下文）
_AI_LANG_BY_EXT = {
    '.py': 'python', '.js': 'javascript', '.jsx': 'javascript',
    '.mjs': 'javascript', '.cjs': 'javascript', '.ts': 'typescript',
    '.tsx': 'typescript', '.sh': 'bash', '.bash': 'bash', '.zsh': 'bash',
    '.json': 'json', '.yml': 'yaml', '.yaml': 'yaml', '.md': 'markdown',
    '.markdown': 'markdown', '.toml': 'toml', '.ini': 'ini', '.conf': 'ini',
    '.cfg': 'ini', '.html': 'html', '.css': 'css', '.c': 'c', '.h': 'c',
    '.cpp': 'cpp', '.cc': 'cpp', '.hpp': 'cpp', '.go': 'go', '.rs': 'rust',
    '.java': 'java', '.rb': 'ruby', '.php': 'php', '.sql': 'sql',
    '.xml': 'xml', '.lua': 'lua', '.swift': 'swift', '.kt': 'kotlin',
}

from ai_completion import InlineCompletionController
from i18n import t
from app_logging import get_logger

logger = get_logger(__name__)


class _LineNumberArea(QWidget):
    """左侧行号条 — 由 CodeEditor 管理绘制"""

    def __init__(self, editor):
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self):
        return QSize(self._editor.line_number_area_width(), 0)

    def mousePressEvent(self, event):
        editor = self._editor
        if event.button() == Qt.MouseButton.LeftButton and event.pos().x() < 15 and editor._markdown_pane():
            block = editor.cursorForPosition(QPoint(0, event.pos().y())).block()
            if editor._foldable(block):
                editor.fold_source(block.blockNumber())
                return
        super().mousePressEvent(event)

    def paintEvent(self, event):
        self._editor.line_number_area_paint_event(event)


class CodeEditor(QPlainTextEdit):
    """带左侧行号条的编辑器"""

    # 由右键菜单 / 快捷键触发，向上转发给 FileEditorWidget → EditorArea
    split_h_requested = pyqtSignal()
    split_v_requested = pyqtSignal()
    close_split_requested = pyqtSignal()
    move_left_requested = pyqtSignal()
    move_up_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self._ime_composing = False
        self._link_popup = None
        self.cursorPositionChanged.connect(self._hide_links)
        self.verticalScrollBar().valueChanged.connect(self._hide_links)
        self._source_folds = []
        self._fold_refresh = QTimer(self)
        self._fold_refresh.setSingleShot(True)
        self._fold_refresh.timeout.connect(self._refresh_folds)
        self.textChanged.connect(self._queue_folds)
        self.cursorPositionChanged.connect(self._reveal_cursor)
        self._line_number_area = _LineNumberArea(self)
        self._line_number_fg = QColor("#5c6370")
        self._line_number_bg = QColor("#21252b")
        self._current_line_color = QColor("#2c313a")
        # 由 _SearchBar 等外部组件注入的额外高亮；与当前行高亮一起合并显示
        self._search_selections: list = []

        self.blockCountChanged.connect(lambda _=0: self._update_viewport_margin())
        self.updateRequest.connect(self._on_update_request)
        self.cursorPositionChanged.connect(self._apply_extra_selections)
        self._update_viewport_margin()
        self._apply_extra_selections()

        # AI 行内补全（灰字建议）。默认关闭，由编辑器标题栏的 ✦ 开关启用。
        self._ai = InlineCompletionController(self)
        self.textChanged.connect(self._ai.on_text_changed)
        self.cursorPositionChanged.connect(self._ai.on_cursor_moved)

    def _queue_folds(self):
        if self._source_folds:
            self._fold_refresh.start(100)

    def _reveal_cursor(self):
        if self._source_folds and not self.textCursor().block().isVisible():
            self._refresh_folds(reveal=self.textCursor().blockNumber())

    def fold_source(self, line=None, collapse=True):
        """None applies to the entire source. A line toggles just that heading."""
        if not collapse and not self._source_folds:
            return
        self._refresh_folds(toggle=line, all_sections=collapse if line is None else None)

    def _refresh_folds(self, toggle=None, all_sections=None, reveal=None):
        self._fold_refresh.stop()
        doc = self.document()
        folded = {c.blockNumber() for c in self._source_folds if c.document() is doc}
        headings = {n: level for n, level, _ in source_headings(self.toPlainText().split('\n'))}
        folded.intersection_update(headings)
        if all_sections is not None:
            folded = set(headings) if all_sections else set()
        elif toggle in headings:
            folded.symmetric_difference_update({toggle})
        if reveal is not None:
            level = 7
            for n in reversed(headings):
                if n <= reveal and headings[n] < level:
                    level = headings[n]
                    if n < reveal:
                        folded.discard(n)
        self._source_folds = [QTextCursor(doc.findBlockByNumber(n)) for n in folded]
        parent = None
        block = doc.begin()
        move = None
        current = self.textCursor().blockNumber()
        while block.isValid():
            n = block.blockNumber()
            if parent is not None and n in headings and headings[n] <= headings[parent]:
                parent = None
            visible = parent is None
            if block.isVisible() != visible or (not visible and block.lineCount()):
                block.setVisible(visible)
                block.setLineCount(max(1, block.layout().lineCount()) if visible else 0)
            if not visible and n == current:
                move = parent
            if visible and n in folded:
                parent = n
            block = block.next()
        doc.markContentsDirty(0, doc.characterCount())
        if move is not None:
            self.setTextCursor(QTextCursor(doc.findBlockByNumber(move)))
        self.viewport().update()
        self._line_number_area.update()

    # ---------- AI 行内补全 ----------

    def paintEvent(self, event):
        """在正常文本之上叠加灰字建议。"""
        super().paintEvent(event)
        if self._ai is not None and self._ai.has_suggestion():
            painter = QPainter(self.viewport())
            try:
                self._ai.paint(painter)
            finally:
                painter.end()

    def inputMethodEvent(self, event):
        self._ime_composing = bool(event.preeditString())
        if self._ime_composing:
            self._hide_links()
            self._ai.dismiss()
        super().inputMethodEvent(event)
        if event.commitString() and not self._ime_composing and '](' in self.textCursor().block().text():
            self._suggest_links()

    def focusOutEvent(self, event):
        self._ime_composing = False
        # 失焦时撤掉灰字建议，避免残留
        if self._ai is not None:
            self._ai.dismiss()
        super().focusOutEvent(event)

    def set_ai_completion_enabled(self, enabled: bool):
        if self._ai is not None:
            self._ai.set_enabled(bool(enabled))

    def set_word_wrap(self, enabled: bool):
        """切换自动换行：开 → 按控件宽度整行换行；关 → 不换行（横向滚动）。"""
        self.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.WidgetWidth if enabled
            else QPlainTextEdit.LineWrapMode.NoWrap)

    def set_ai_ghost_color(self, color):
        if self._ai is not None:
            self._ai.set_color(color)

    def set_ai_ghost_bg(self, color):
        if self._ai is not None:
            self._ai.set_bg_color(color)

    def set_ai_ghost_fg(self, color):
        """编辑器正文颜色：行中触发时用于重画被灰字推后的剩余文本。"""
        if self._ai is not None:
            self._ai.set_fg_color(color)

    def ai_get_config(self):
        """向上找主窗口拿补全用的 LLM 配置（优先专用「completion/补全」配置，
        否则回退默认配置；均为 OpenAI 兼容）。"""
        win = self.window()
        getter = (getattr(win, 'get_completion_llm_config', None)
                  or getattr(win, 'get_llm_config', None))
        if getter is None:
            return None
        try:
            return getter()
        except Exception:
            logger.debug("ai_get_config: provider failed", exc_info=True)
            return None

    def ai_get_language(self) -> str:
        """根据当前文件扩展名推断语言，供提示词使用。"""
        w = self.parent()
        while w is not None and not hasattr(w, 'get_current_file'):
            w = w.parent()
        fp = None
        if w is not None:
            try:
                fp = w.get_current_file()
            except Exception:
                fp = None
        if not fp:
            return 'text'
        name = Path(fp).name.lower()
        if name == 'dockerfile':
            return 'dockerfile'
        if name == 'makefile':
            return 'makefile'
        ext = Path(fp).suffix.lower()
        return _AI_LANG_BY_EXT.get(ext, ext.lstrip('.') or 'text')

    def wheelEvent(self, event):
        """按住 Cmd/Ctrl 滚轮：当作普通滚动，绝不缩放字体。

        QPlainTextEdit 自带「Ctrl+滚轮缩放字体」，触控板上极易误触。这里把按住
        修饰键的滚轮事件改写成「无修饰键」后再交给基类，从而保留原生滚动（含触控板
        惯性），但不会触发字体缩放。需要缩放请用 Cmd +/-。
        """
        if event.modifiers() & (Qt.KeyboardModifier.ControlModifier
                                | Qt.KeyboardModifier.MetaModifier):
            stripped = QWheelEvent(
                event.position(), event.globalPosition(),
                event.pixelDelta(), event.angleDelta(),
                event.buttons(), Qt.KeyboardModifier.NoModifier,
                event.phase(), event.inverted(),
            )
            super().wheelEvent(stripped)
            event.accept()
            return
        super().wheelEvent(event)

    def contextMenuEvent(self, event):
        """在默认编辑菜单（撤销/剪切/复制/粘贴…）末尾追加分屏项。"""
        menu = self.createStandardContextMenu()
        pane = self._markdown_pane()
        if pane and not self.isReadOnly():
            menu.addSeparator()
            pane._source_actions(menu, self.cursorForPosition(event.pos()))
            for name, shortcut in markdown_editing.format_actions():
                if not markdown_editing.can_format(self, name):
                    continue
                action = menu.addAction(t('editor.' + name) + '\t' + shortcut)
                action.triggered.connect(
                    lambda checked=False, name=name: markdown_editing.format_selection(self, name))
        self.append_pane_actions(menu)
        menu.exec(event.globalPos())

    def append_pane_actions(self, menu):
        """向 menu 末尾追加窗格级动作（保存/自动换行/分屏/移动）。

        源码页与 Markdown 预览页共用：预览页的 QTextBrowser 没有这些项，
        由 FileEditorWidget 把预览页的标准菜单传进来复用，信号仍从本编辑器
        冒泡到所属窗格，行为与源码页完全一致。
        """
        # 编辑器自身的 `QWidget {background-color}` 样式表会级联到这个子菜单的每个
        # item，盖住 Qt 默认的 hover 高亮。这里补回 :selected 高亮并把常态底色置透明。
        area = self._find_editor_area()
        theme = area.theme if area is not None else {}
        accent = theme.get('accent', '#667eea')
        text_dim = theme.get('text_dim', '#888888')
        menu.setStyleSheet(f"""
            QMenu::item {{ background-color: transparent; }}
            QMenu::item:selected {{ background-color: {accent}; color: #ffffff; }}
            QMenu::item:disabled {{ color: {text_dim}; background-color: transparent; }}
        """)

        menu.addSeparator()
        # 用菜单当前文字色绘制图标，自动适配深/浅主题
        icon_color = menu.palette().color(QPalette.ColorRole.WindowText)
        # 保存当前文件（与 Cmd+S 一致），仅在有打开文件时可用
        act_save = menu.addAction(self._split_menu_icon('save', icon_color), t("editor.save_menu"))
        pane_for_save = self._find_pane()
        act_save.setEnabled(bool(pane_for_save and pane_for_save.get_current_file()))
        act_save.triggered.connect(self._context_save)

        # 自动保存（离开编辑器时静默存盘）。与自动换行同为全局开关、重启记住。
        act_auto = menu.addAction(t("editor.auto_save_menu"))
        act_auto.setCheckable(True)
        act_auto.setChecked(bool(area.is_auto_save_enabled()) if area is not None else False)
        act_auto.setToolTip(t("editor.auto_save_tooltip"))
        if area is not None:
            act_auto.triggered.connect(
                lambda checked: area.auto_save_toggled.emit(bool(checked)))
        else:
            act_auto.setEnabled(False)

        # 自动换行（全局开关，所有窗格统一、重启记住）。改动经 area 信号冒泡到主窗口落盘。
        act_wrap = menu.addAction(t("editor.word_wrap_menu"))
        act_wrap.setCheckable(True)
        act_wrap.setChecked(bool(area.is_word_wrap_enabled()) if area is not None else False)
        if area is not None:
            act_wrap.triggered.connect(
                lambda checked: area.word_wrap_toggled.emit(bool(checked)))
        else:
            act_wrap.setEnabled(False)

        markdown = self._markdown_pane()
        if markdown:
            wrap = menu.addMenu(t('editor.md_wrap'))
            group = QActionGroup(wrap)
            for mode, key in [('inherit', 'editor.inherit_wrap'), ('on', 'status.enabled'),
                              ('off', 'status.disabled')]:
                action = wrap.addAction(t(key))
                group.addAction(action)
                action.setCheckable(True)
                action.setChecked(markdown._md_wrap == mode)
                action.triggered.connect(lambda checked, m=mode: markdown._set_md_wrap(m))

        menu.addSeparator()
        act_h = menu.addAction(self._split_menu_icon('h', icon_color), t("editor.split_h_menu"))
        act_h.triggered.connect(self.split_h_requested.emit)
        act_v = menu.addAction(self._split_menu_icon('v', icon_color), t("editor.split_v_menu"))
        act_v.triggered.connect(self.split_v_requested.emit)
        # 关闭当前分屏：仅在编辑器组里有多个窗格时可用（area 已在上方求得）
        act_close = menu.addAction(self._split_menu_icon('close', icon_color), t("editor.close_split_menu"))
        act_close.setEnabled(bool(area and len(area.panes) > 1))
        act_close.triggered.connect(self.close_split_requested.emit)

        # 移动当前分屏（与终端一致）：仅在有多个窗格时出现
        pane = self._find_pane()
        if area is not None and pane is not None and len(area.panes) > 1:
            menu.addSeparator()
            act_left = menu.addAction(self._split_menu_icon('left', icon_color), t("editor.move_left_menu"))
            act_left.setEnabled(area.can_move_left(pane))
            act_left.triggered.connect(self.move_left_requested.emit)
            act_up = menu.addAction(self._split_menu_icon('up', icon_color), t("editor.move_up_menu"))
            act_up.setEnabled(area.can_move_up(pane))
            act_up.triggered.connect(self.move_up_requested.emit)

    @staticmethod
    def _split_menu_icon(kind: str, color: QColor) -> QIcon:
        """画一个 16×16 的菜单图标：'h' 竖分隔、'v' 横分隔、'close' 打叉、
        'left' 左箭头、'up' 上箭头。"""
        pm = QPixmap(16, 16)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(color)
        if kind in ('h', 'v', 'close'):
            rect = QRect(3, 4, 10, 8)  # x3..13, y4..12, 中心 (8, 8)
            painter.drawRoundedRect(rect, 2, 2)
            if kind == 'h':
                painter.drawLine(8, 4, 8, 12)       # 竖向分隔 → 左右分屏
            elif kind == 'v':
                painter.drawLine(3, 8, 13, 8)       # 横向分隔 → 上下分屏
            elif kind == 'close':
                painter.drawLine(5, 6, 11, 10)      # × 关闭
                painter.drawLine(11, 6, 5, 10)
        elif kind == 'left':                        # ← 左箭头
            painter.drawLine(4, 8, 12, 8)
            painter.drawLine(4, 8, 8, 4)
            painter.drawLine(4, 8, 8, 12)
        elif kind == 'up':                          # ↑ 上箭头
            painter.drawLine(8, 4, 8, 12)
            painter.drawLine(8, 4, 4, 8)
            painter.drawLine(8, 4, 12, 8)
        elif kind == 'save':                        # 软盘（保存）
            painter.drawRoundedRect(QRect(3, 3, 10, 10), 1, 1)  # 外壳
            painter.drawRect(QRect(5, 3, 6, 3))                 # 顶部滑片
            painter.drawRect(QRect(6, 9, 4, 3))                 # 底部标签
        painter.end()
        return QIcon(pm)

    def _find_editor_area(self):
        """沿父链向上找到所属的 EditorArea（找不到返回 None）。"""
        p = self.parent()
        while p is not None:
            if type(p).__name__ == 'EditorArea':
                return p
            p = p.parent()
        return None

    def _find_pane(self):
        """沿父链向上找到所属的 FileEditorWidget 窗格（找不到返回 None）。"""
        p = self.parent()
        while p is not None:
            if type(p).__name__ == 'FileEditorWidget':
                return p
            p = p.parent()
        return None

    def _context_save(self):
        """右键菜单「保存」：存当前编辑器所属窗格的文件。"""
        pane = self._find_pane()
        if pane is not None:
            pane.save_file()

    def line_number_area_width(self) -> int:
        digits = max(3, len(str(max(1, self.blockCount()))))
        return self.fontMetrics().horizontalAdvance('9') * digits + 12

    def _update_viewport_margin(self):
        self.setViewportMargins(self.line_number_area_width(), 0, 0, 0)

    def _on_update_request(self, rect, dy):
        if dy:
            self._line_number_area.scroll(0, dy)
        else:
            self._line_number_area.update(
                0, rect.y(), self._line_number_area.width(), rect.height()
            )
        if rect.contains(self.viewport().rect()):
            self._update_viewport_margin()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._line_number_area.setGeometry(
            QRect(cr.left(), cr.top(), self.line_number_area_width(), cr.height())
        )

    def focusNextPrevChild(self, _next):
        # 禁用 Tab / Shift+Tab 的焦点切换；否则 Backtab 在到达 keyPressEvent
        # 之前就被 Qt 焦点遍历机制吃掉，导致 Shift+Tab 反缩进失效。
        return False

    def _image_drag(self, event):
        if (not self.isReadOnly() and self._markdown_pane() and self._markdown_image_files(event.mimeData())
                and event.possibleActions() & Qt.DropAction.CopyAction):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            return True
        return False

    def dragEnterEvent(self, event):
        if not self._image_drag(event):
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if not self._image_drag(event):
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        if self._image_drag(event):
            self.setTextCursor(self.cursorForPosition(event.position().toPoint()))
            self._markdown_pane()._paste_markdown_images(event.mimeData())
            return
        super().dropEvent(event)

    def insertFromMimeData(self, source):
        """粘贴归一化：U+2028/U+2029/\\r 一律替换为真实换行 \\n。

        含 U+2028（行分隔符）的剪贴板文本会把多个视觉行挤进同一个 block，
        引发与 Shift+Return 相同的按块高亮/行号错位问题（见 keyPressEvent
        的回车注释），且保存后 shell/python 不认它是换行。
        """
        if self.isReadOnly():
            return
        pane = self._markdown_pane()
        if (pane and source and source.hasText()
                and (source.hasFormat('text/tab-separated-values')
                     or (source.hasHtml() and re.search(r'<table\b', source.html(), re.I)))
                and markdown_editing.paste_table(self, source.text())):
            return
        if pane is not None and self._has_markdown_image(source):
            pane._paste_markdown_images(source)
            return
        if source is not None and source.hasText():
            text = source.text()
            if pane and markdown_editing.paste_link(self, text):
                return
            if ('\u2028' in text or '\u2029' in text or '\r' in text):
                text = (text.replace('\r\n', '\n').replace('\r', '\n')
                            .replace('\u2028', '\n').replace('\u2029', '\n'))
                self.textCursor().insertText(text)
                return
        super().insertFromMimeData(source)

    def _markdown_pane(self):
        pane = self._find_pane()
        if (pane is not None and pane._current_file and
                Path(pane._current_file).suffix.lower() in ('.md', '.markdown')):
            return pane
        return None

    @staticmethod
    def _markdown_image_files(source):
        """Only consume file URLs when the entire selection consists of images."""
        urls = source.urls() if source is not None and source.hasUrls() else []
        if urls and all(url.isLocalFile() and
                        Path(url.toLocalFile()).suffix.lower() in _IMAGE_EXTENSIONS
                        for url in urls):
            return [url.toLocalFile() for url in urls]
        return []

    @classmethod
    def _has_markdown_image(cls, source):
        return source is not None and (source.hasImage() or bool(cls._markdown_image_files(source)))

    def canInsertFromMimeData(self, source):
        # QPlainTextEdit otherwise disables Paste for image-only clipboards,
        # preventing both the shortcut and its standard context menu action.
        if (not self.isReadOnly() and self._markdown_pane() is not None and
                self._has_markdown_image(source)):
            return True
        return super().canInsertFromMimeData(source)

    @staticmethod
    def _foldable(block):
        return (block.isValid() and block.next().isValid() and block.previous().userState() <= 0
                and next(source_headings([block.text(), block.next().text()]), (None,))[0] == 0)

    def line_number_area_paint_event(self, event):
        painter = QPainter(self._line_number_area)
        painter.fillRect(event.rect(), self._line_number_bg)
        painter.setFont(self.font())
        painter.setPen(self._line_number_fg)

        block = self.firstVisibleBlock()
        block_number = block.blockNumber()
        top = int(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + int(self.blockBoundingRect(block).height())
        line_height = self.fontMetrics().height()
        right_pad = 6
        width = self._line_number_area.width() - right_pad
        markdown = self._markdown_pane() is not None

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.drawText(
                    0, top, width, line_height,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    str(block_number + 1),
                )
                if markdown and self._foldable(block):
                    painter.drawText(0, top, 14, line_height, Qt.AlignmentFlag.AlignCenter,
                                     '▾' if block.next().isVisible() else '▸')
            block = block.next()
            top = bottom
            bottom = top + int(self.blockBoundingRect(block).height())
            block_number += 1

    def set_line_number_colors(self, fg: str, bg: str):
        self._line_number_fg = QColor(fg)
        self._line_number_bg = QColor(bg)
        self._line_number_area.update()

    def set_current_line_color(self, color: str):
        self._current_line_color = QColor(color)
        self._apply_extra_selections()

    def set_search_selections(self, selections: list):
        """供 _SearchBar 调用：注入搜索高亮，由 CodeEditor 与当前行一起合并"""
        self._search_selections = list(selections or [])
        self._apply_extra_selections()

    def _apply_extra_selections(self):
        """把当前行高亮 + 搜索高亮合并后写回 setExtraSelections。
        当前行放最前，避免覆盖搜索的命中色。"""
        selections = []
        if not self.isReadOnly():
            line_sel = QTextEdit.ExtraSelection()
            fmt = QTextCharFormat()
            fmt.setBackground(self._current_line_color)
            fmt.setProperty(QTextCharFormat.Property.FullWidthSelection, True)
            line_sel.format = fmt
            cursor = self.textCursor()
            cursor.clearSelection()
            line_sel.cursor = cursor
            selections.append(line_sel)
        selections.extend(self._search_selections)
        self.setExtraSelections(selections)

    # ---- Tab / Shift+Tab：4 空格缩进，支持多行选区 ----
    INDENT_UNIT = '    '
    _AUTO_PAIRS = {'(': ')', '[': ']', '{': '}', '"': '"', "'": "'"}

    def keyPressEvent(self, event):
        key = event.key()
        mods = event.modifiers()
        text = event.text()
        if self._ime_composing:
            super().keyPressEvent(event)
            return
        popup = self._link_popup
        if popup and popup.isVisible():
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                popup.setCurrentRow((popup.currentRow() + (1 if key == Qt.Key.Key_Down else -1)) % popup.count())
                return
            if key in (Qt.Key.Key_Enter, Qt.Key.Key_Return, Qt.Key.Key_Tab):
                self._accept_link(popup.currentItem())
                return
            if key == Qt.Key.Key_Escape:
                self._hide_links()
                return
        plain_modifier = not (
            mods & (Qt.KeyboardModifier.ControlModifier
                    | Qt.KeyboardModifier.MetaModifier
                    | Qt.KeyboardModifier.AltModifier)
        )

        # AI 行内补全：有灰字建议时 Tab 接受 / Esc 取消（优先于缩进等逻辑）
        if self._ai is not None and self._ai.has_suggestion():
            if key == Qt.Key.Key_Tab and plain_modifier:
                if self._ai.accept():
                    event.accept()
                    return
            if key == Qt.Key.Key_Escape:
                self._ai.dismiss()
                event.accept()
                return
        # AI 手动触发：Alt+\
        if (self._ai is not None and key == Qt.Key.Key_Backslash
                and (mods & Qt.KeyboardModifier.AltModifier)):
            self._ai.request_now()
            event.accept()
            return

        if not plain_modifier:
            operation = markdown_editing.format_key(event)
            if operation and self._markdown_pane() and markdown_editing.can_format(self, operation):
                markdown_editing.format_selection(self, operation)
                event.accept()
                return

        # 自动配对：开括号 / 引号
        if plain_modifier and text in self._AUTO_PAIRS:
            if self._handle_open_pair(text):
                return

        # 自动跳过：右括号在已有右括号前则跳过（避免双写）
        if plain_modifier and text in (')', ']', '}'):
            if self._handle_skip_close(text):
                return

        # Backspace：删除紧邻的空配对（光标在 `(|)` 时一次删掉两边）
        if key == Qt.Key.Key_Backspace and plain_modifier and not (
            mods & Qt.KeyboardModifier.ShiftModifier
        ):
            if self._handle_pair_backspace():
                return

        if (key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)
                and mods in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ShiftModifier)
                and self._markdown_pane()):
            reverse = key == Qt.Key.Key_Backtab or bool(mods & Qt.KeyboardModifier.ShiftModifier)
            if markdown_editing.table_tab(self, reverse) or markdown_editing.indent_list(self, reverse):
                return

        # Shift+Tab 在 Qt 中通常表现为 Key_Backtab
        if key == Qt.Key.Key_Backtab or (
            key == Qt.Key.Key_Tab and mods & Qt.KeyboardModifier.ShiftModifier
        ):
            self._unindent_selection()
            return

        if key == Qt.Key.Key_Tab and not (
            mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier
                    | Qt.KeyboardModifier.AltModifier)
        ):
            cursor = self.textCursor()
            # 有任何选区都按「整行缩进」处理，否则连按第二次会把整行替换成 4 个空格
            if cursor.hasSelection():
                self._indent_selection()
            else:
                cursor.insertText(self.INDENT_UNIT)
            return

        # Enter / Return：继承上一行缩进；Python 在 `:` 结尾时多加一级。
        # Shift+Enter 一并按普通回车处理：QPlainTextEdit 原生 Shift+Return 会
        # 插入 U+2028 软换行——两个视觉行挤进同一个 block，语法高亮按块着色
        # （`## 注释` 后的命令整行被染成注释色）、行号与当前行高亮全部错位，
        # 保存后 U+2028 原样进文件而 bash/python 不认它是换行。代码编辑器里
        # 软换行没有正当用途，统一插入真实换行（见 tests/test_editor_soft_linebreak.py）。
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
            mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier
                    | Qt.KeyboardModifier.AltModifier)
        ):
            if self.isReadOnly():
                return
            if (mods == Qt.KeyboardModifier.NoModifier and self._markdown_pane()
                    and markdown_editing.continue_markdown(self)):
                return
            self._insert_newline_with_indent()
            return

        super().keyPressEvent(event)
        if (text or key == Qt.Key.Key_Backspace) and '](' in self.textCursor().block().text():
            self._suggest_links()

    def _hide_links(self):
        if self._link_popup:
            self._link_popup.hide()

    def _accept_link(self, item):
        prefix = markdown_editing.link_prefix(self)
        self._hide_links()
        if prefix is None or not item or not self._markdown_pane():
            return
        cursor = self.textCursor()
        start = cursor.position() - utf16_length(prefix)
        suffix = QTextCursor(cursor)
        suffix.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        remainder = suffix.selectedText()
        # Retain a heading fragment and optional title when replacing a file.
        pattern = r'[^\s)]*' if prefix.startswith('#') else r'[^#\s)]*'
        end = cursor.position() + utf16_length(re.match(pattern, remainder)[0])
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(item.data(Qt.ItemDataRole.UserRole))
        self.setTextCursor(cursor)
        if item.text().endswith('/'):
            self._suggest_links()

    def _suggest_links(self):
        from PyQt6.QtWidgets import QListWidget, QListWidgetItem
        from urllib.parse import unquote
        pane = self._markdown_pane()
        prefix = markdown_editing.link_prefix(self)
        if not pane or not prefix or self._ime_composing:
            return
        choices = []
        if prefix.startswith('#'):
            # Use rendered titles, including links, emphasis and duplicate suffixes.
            start = self.textCursor().position() - utf16_length(prefix)
            key = (self.document(), start, self.document().characterCount() - utf16_length(prefix))
            if prefix == '#' or getattr(self, '_slug_key', None) != key:
                doc = QTextDocument()
                doc.setLayoutEnabled(False)
                doc.setMarkdown(self.toPlainText(), QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                                | QTextDocument.MarkdownFeature.MarkdownNoHTML)
                self._slug_choices = [slug for slug, _ in pane._heading_slugs(doc)]
                self._slug_key = key
            for slug in self._slug_choices:
                if slug and ('#' + slug).startswith(prefix.lower()):
                    choices.append(('#' + slug, '#' + slug))
                    if len(choices) == 50:
                        break
        elif pane._reading_key() and not re.search(r'[:#\\]|^/', prefix):
            parent, sep, query = prefix.rpartition('/')
            directory = unquote(parent)
            if directory.startswith(('/', '\\')) or ':' in directory or '\x00' in directory:
                return
            try:
                with os.scandir(Path(pane._current_file).parent / directory) as entries:
                    for entry in entries:
                        if entry.name.startswith('.') or not entry.name.casefold().startswith(unquote(query).casefold()):
                            continue
                        name = entry.name + ('/' if entry.is_dir() else '')
                        choices.append((name, parent + sep + quote(name)))
                        if len(choices) == 50:
                            break
            except OSError:
                return
            choices.sort()
        if not choices:
            return
        if self._link_popup is None:
            self._link_popup = QListWidget(self.viewport())
            self._link_popup.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._link_popup.itemClicked.connect(self._accept_link)
        popup = self._link_popup
        popup.clear()
        for name, value in choices:
            QListWidgetItem(name, popup).setData(Qt.ItemDataRole.UserRole, value)
        popup.setCurrentRow(0)
        rect = self.cursorRect()
        height = min(6, len(choices)) * popup.sizeHintForRow(0) + 6
        width = min(self.viewport().width(), 320)
        y = rect.bottom() + 3
        if y + height > self.viewport().height() and rect.top() > height:
            y = rect.top() - height - 3
        popup.setGeometry(min(rect.x(), self.viewport().width() - width), y, width, height)
        popup.show()
        popup.raise_()

    def _insert_newline_with_indent(self):
        cursor = self.textCursor()
        # 当前块（行）从行首到光标位置的文本，用于决定缩进
        block = cursor.block()
        col = cursor.positionInBlock()
        line_text = block.text()
        # 当前行行首的连续空白
        leading_ws = ''
        for ch in line_text:
            if ch in (' ', '\t'):
                leading_ws += ch
            else:
                break

        extra_indent = ''
        # Python 风格：光标前去掉行内注释/空白，若以 `:` 结尾则多缩进一级
        # 只在 .py 文件启用，避免影响其它语言
        if self._is_python_file():
            before_cursor = line_text[:col]
            # 粗略剥离行尾注释（不处理 # 在字符串中的情形，足够日常使用）
            hash_idx = self._find_unquoted_hash(before_cursor)
            if hash_idx >= 0:
                before_cursor = before_cursor[:hash_idx]
            if before_cursor.rstrip().endswith(':'):
                extra_indent = self.INDENT_UNIT

        cursor.beginEditBlock()
        try:
            cursor.insertText('\n' + leading_ws + extra_indent)
        finally:
            cursor.endEditBlock()

    def _is_python_file(self) -> bool:
        # 通过祖先 FileEditorWidget 拿到当前文件路径
        parent = self.parent()
        while parent is not None:
            cur_file = getattr(parent, '_current_file', None)
            if cur_file:
                return cur_file.lower().endswith('.py')
            parent = parent.parent()
        return False

    @staticmethod
    def _find_unquoted_hash(text: str) -> int:
        """返回首个不在字符串中的 `#` 位置，找不到返回 -1。简化处理：不解析三引号。"""
        in_single = False
        in_double = False
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == '\\' and (in_single or in_double):
                i += 2
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif ch == '#' and not in_single and not in_double:
                return i
            i += 1
        return -1

    # ---- 括号 / 引号自动配对 ----
    def _char_at(self, cursor, offset: int) -> str:
        block = cursor.block()
        col = cursor.positionInBlock() + offset
        text = block.text()
        if 0 <= col < len(text):
            return text[col]
        return ''

    def _handle_open_pair(self, ch: str) -> bool:
        pair = self._AUTO_PAIRS[ch]
        cursor = self.textCursor()

        if cursor.hasSelection():
            # 用一对包裹选区，保留选区便于继续编辑
            sel_start = cursor.selectionStart()
            sel_end = cursor.selectionEnd()
            sel_text = cursor.selectedText()
            cursor.beginEditBlock()
            try:
                cursor.insertText(ch + sel_text + pair)
            finally:
                cursor.endEditBlock()
            new_cursor = self.textCursor()
            new_cursor.setPosition(sel_start + 1)
            new_cursor.setPosition(sel_end + 1, QTextCursor.MoveMode.KeepAnchor)
            self.setTextCursor(new_cursor)
            return True

        nxt = self._char_at(cursor, 0)
        prv = self._char_at(cursor, -1)

        if ch in ('"', "'"):
            # 引号 1：已紧邻同款引号 → 跳过（避免双写）
            if nxt == ch:
                cursor.movePosition(QTextCursor.MoveOperation.Right)
                self.setTextCursor(cursor)
                return True
            # 引号 2：与标识符相邻则不自动配（如 don't、前缀 f"…"）
            ident = lambda c: c.isalnum() or c == '_'
            if ident(prv) or ident(nxt):
                return False

        cursor.insertText(ch + pair)
        cursor.movePosition(QTextCursor.MoveOperation.Left)
        self.setTextCursor(cursor)
        return True

    def _handle_skip_close(self, ch: str) -> bool:
        cursor = self.textCursor()
        if cursor.hasSelection():
            return False
        if self._char_at(cursor, 0) != ch:
            return False
        cursor.movePosition(QTextCursor.MoveOperation.Right)
        self.setTextCursor(cursor)
        return True

    def _handle_pair_backspace(self) -> bool:
        cursor = self.textCursor()
        if cursor.hasSelection():
            return False
        prv = self._char_at(cursor, -1)
        nxt = self._char_at(cursor, 0)
        if prv in self._AUTO_PAIRS and self._AUTO_PAIRS[prv] == nxt:
            cursor.beginEditBlock()
            try:
                cursor.deletePreviousChar()
                cursor.deleteChar()
            finally:
                cursor.endEditBlock()
            return True
        return False

    def _selection_spans_multiple_lines(self, cursor) -> bool:
        doc = self.document()
        start_block = doc.findBlock(cursor.selectionStart())
        end_block = doc.findBlock(cursor.selectionEnd())
        return start_block.blockNumber() != end_block.blockNumber()

    def _selection_block_range(self, cursor):
        """返回 (start_block, end_block, had_selection)，end 在行首时回退一行"""
        doc = self.document()
        sel_start = cursor.selectionStart()
        sel_end = cursor.selectionEnd()
        had_selection = sel_start != sel_end
        start_block = doc.findBlock(sel_start)
        end_block = doc.findBlock(sel_end)
        if had_selection and sel_end == end_block.position() and end_block != start_block:
            end_block = end_block.previous()
        return start_block, end_block, had_selection

    def _restore_block_selection(self, start_blk_num, end_blk_num):
        doc = self.document()
        new_start = doc.findBlockByNumber(start_blk_num)
        new_end = doc.findBlockByNumber(end_blk_num)
        if not new_start.isValid() or not new_end.isValid():
            return
        new_cursor = self.textCursor()
        new_cursor.setPosition(new_start.position())
        end_pos = new_end.position() + max(0, new_end.length() - 1)
        new_cursor.setPosition(end_pos, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(new_cursor)

    def _indent_selection(self):
        cursor = self.textCursor()
        start_block, end_block, _ = self._selection_block_range(cursor)
        start_num = start_block.blockNumber()
        end_num = end_block.blockNumber()
        doc = self.document()

        edit_cursor = QTextCursor(doc)
        edit_cursor.beginEditBlock()
        try:
            for blk_num in range(end_num, start_num - 1, -1):
                blk = doc.findBlockByNumber(blk_num)
                if not blk.isValid():
                    continue
                edit_cursor.setPosition(blk.position())
                edit_cursor.insertText(self.INDENT_UNIT)
        finally:
            edit_cursor.endEditBlock()

        self._restore_block_selection(start_num, end_num)

    def _unindent_selection(self):
        cursor = self.textCursor()
        start_block, end_block, had_selection = self._selection_block_range(cursor)
        start_num = start_block.blockNumber()
        end_num = end_block.blockNumber()
        doc = self.document()

        edit_cursor = QTextCursor(doc)
        edit_cursor.beginEditBlock()
        try:
            for blk_num in range(end_num, start_num - 1, -1):
                blk = doc.findBlockByNumber(blk_num)
                if not blk.isValid():
                    continue
                text = blk.text()
                if not text:
                    continue
                # 优先吃掉一个 Tab；否则最多吃掉 4 个前导空格
                if text.startswith('\t'):
                    remove_count = 1
                else:
                    remove_count = 0
                    for i in range(min(len(self.INDENT_UNIT), len(text))):
                        if text[i] == ' ':
                            remove_count += 1
                        else:
                            break
                if remove_count <= 0:
                    continue
                edit_cursor.setPosition(blk.position())
                edit_cursor.setPosition(
                    blk.position() + remove_count,
                    QTextCursor.MoveMode.KeepAnchor,
                )
                edit_cursor.removeSelectedText()
        finally:
            edit_cursor.endEditBlock()

        if had_selection:
            self._restore_block_selection(start_num, end_num)


class _SearchBar(QFrame):
    """文件编辑器顶部的查找/替换栏（Cmd+F 唤出查找，Cmd+H 唤出含替换）

    - 实时搜索：输入即匹配
    - 高亮所有命中，当前命中用更深色突出
    - Enter / Shift+Enter 跳转下一个 / 上一个
    - Esc 关闭并把焦点还给编辑器
    - 左侧的 ▸/▾ 按钮可展开/收起替换行
    """

    replace_requested = pyqtSignal()

    def __init__(self, editor: QPlainTextEdit, theme: dict, parent=None):
        super().__init__(parent)
        self.editor = editor
        self.theme = theme or {}
        self._matches = []
        self._current = -1
        self._supplementary_positions = array('I')
        self._matched_revision = -1
        self._select_on_update = False
        # 输入防抖：大文件下每敲一键就全文 finditer + 重建高亮太重。
        # 必须连绑定方法而非 lambda：lambda 不随接收者销毁自动断开，
        # 已排队的 timeout 会投递到删掉的对象上（崩溃）
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(120)
        self._debounce.timeout.connect(self._on_debounce_timeout)
        self.editor.textChanged.connect(self._on_document_changed)

        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 4, 8, 4)
        outer.setSpacing(4)

        # === 第一行：查找 ===
        find_row = QHBoxLayout()
        find_row.setSpacing(6)

        # 折叠/展开替换行的小箭头
        self.toggle_replace_btn = QPushButton("▸")
        self.toggle_replace_btn.setFixedSize(18, 22)
        self.toggle_replace_btn.setToolTip(t("editor.search_toggle_replace_tooltip"))
        self.toggle_replace_btn.clicked.connect(self._toggle_replace_row)
        find_row.addWidget(self.toggle_replace_btn)

        self.input = QLineEdit()
        self.input.setPlaceholderText(t("editor.search_placeholder"))
        self.input.textChanged.connect(self._on_text_changed)
        self.input.returnPressed.connect(self._goto_next)
        self.input.installEventFilter(self)
        find_row.addWidget(self.input, 1)

        self.count_label = QLabel("")
        self.count_label.setMinimumWidth(60)
        self.count_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        find_row.addWidget(self.count_label)

        self.case_btn = QPushButton("Aa")
        self.case_btn.setCheckable(True)
        self.case_btn.setFixedSize(28, 22)
        self.case_btn.setToolTip(t("editor.search_case_tooltip"))
        self.case_btn.toggled.connect(lambda _: self._update_matches(reset_current=False))
        find_row.addWidget(self.case_btn)

        self.word_btn = QPushButton("│ab│")
        self.word_btn.setCheckable(True)
        self.word_btn.setFixedSize(36, 22)
        self.word_btn.setToolTip(t("editor.search_word_tooltip"))
        self.word_btn.toggled.connect(lambda _: self._update_matches(reset_current=False))
        find_row.addWidget(self.word_btn)

        self.regex_btn = QPushButton(".*")
        self.regex_btn.setCheckable(True)
        self.regex_btn.setFixedSize(28, 22)
        self.regex_btn.setToolTip(t("editor.search_regex_tooltip"))
        self.regex_btn.toggled.connect(lambda _: self._update_matches(reset_current=False))
        find_row.addWidget(self.regex_btn)

        self.prev_btn = QPushButton("↑")
        self.prev_btn.setFixedSize(28, 22)
        self.prev_btn.setToolTip(t("editor.search_prev_tooltip"))
        self.prev_btn.clicked.connect(self._goto_prev)
        find_row.addWidget(self.prev_btn)

        self.next_btn = QPushButton("↓")
        self.next_btn.setFixedSize(28, 22)
        self.next_btn.setToolTip(t("editor.search_next_tooltip"))
        self.next_btn.clicked.connect(self._goto_next)
        find_row.addWidget(self.next_btn)

        self.close_btn = QPushButton("×")
        self.close_btn.setFixedSize(22, 22)
        self.close_btn.setToolTip(t("editor.search_close_tooltip"))
        self.close_btn.clicked.connect(self.close_search)
        find_row.addWidget(self.close_btn)

        outer.addLayout(find_row)

        # === 第二行：替换（默认隐藏）===
        self.replace_row_widget = QWidget()
        replace_row = QHBoxLayout(self.replace_row_widget)
        replace_row.setContentsMargins(0, 0, 0, 0)
        replace_row.setSpacing(6)

        # 占位，让替换输入框与上方查找输入框左缘对齐（对齐 toggle 按钮宽度）
        spacer = QWidget()
        spacer.setFixedWidth(18)
        replace_row.addWidget(spacer)

        self.replace_input = QLineEdit()
        self.replace_input.textChanged.connect(self._clear_replacement_error)
        self.replace_input.setPlaceholderText(t("editor.replace_placeholder"))
        self.replace_input.returnPressed.connect(self._replace_one)
        self.replace_input.installEventFilter(self)
        replace_row.addWidget(self.replace_input, 1)

        # 留与上行 count_label 同宽的占位，保持按钮列对齐
        replace_spacer = QWidget()
        replace_spacer.setMinimumWidth(60)
        replace_row.addWidget(replace_spacer)

        self.replace_one_btn = QPushButton(t("editor.replace_one_label"))
        self.replace_one_btn.setFixedHeight(22)
        self.replace_one_btn.setToolTip(t("editor.replace_one_tooltip"))
        self.replace_one_btn.clicked.connect(self._replace_one)
        replace_row.addWidget(self.replace_one_btn)

        self.replace_all_btn = QPushButton(t("editor.replace_all_label"))
        self.replace_all_btn.setFixedHeight(22)
        self.replace_all_btn.setToolTip(t("editor.replace_all_tooltip"))
        self.replace_all_btn.clicked.connect(self._replace_all)
        replace_row.addWidget(self.replace_all_btn)

        outer.addWidget(self.replace_row_widget)
        self.replace_row_widget.hide()

        self.apply_theme(self.theme)
        self.hide()

    def apply_theme(self, theme: dict):
        self.theme = theme or {}
        bg_medium = self.theme.get('bg_medium', '#16213e')
        bg_dark = self.theme.get('bg_dark', '#1a1a2e')
        text = self.theme.get('text', '#eaeaea')
        text_dim = self.theme.get('text_dim', '#888888')
        border = self.theme.get('border', '#3d3d5c')
        accent = self.theme.get('accent', '#667eea')
        accent_hover = self.theme.get('accent_hover', '#7a8efa')

        self.setStyleSheet(f"""
            _SearchBar, QFrame#_SearchBar {{
                background-color: {bg_medium};
                border-bottom: 1px solid {border};
            }}
            QLineEdit {{
                background-color: {bg_dark};
                color: {text};
                border: 1px solid {border};
                border-radius: 3px;
                padding: 2px 6px;
                selection-background-color: {accent};
                selection-color: white;
            }}
            QLineEdit:focus {{
                border: 1px solid {accent};
            }}
            QLabel {{
                color: {text_dim};
            }}
            QPushButton {{
                background-color: transparent;
                color: {text_dim};
                border: 1px solid transparent;
                border-radius: 3px;
                font-weight: bold;
            }}
            QPushButton:hover {{
                background-color: {bg_dark};
                color: {text};
                border: 1px solid {border};
            }}
            QPushButton:checked {{
                background-color: {accent};
                color: white;
                border: 1px solid {accent_hover};
            }}
        """)

    def apply_language(self):
        self.input.setPlaceholderText(t("editor.search_placeholder"))
        self.case_btn.setToolTip(t("editor.search_case_tooltip"))
        self.word_btn.setToolTip(t("editor.search_word_tooltip"))
        self.regex_btn.setToolTip(t("editor.search_regex_tooltip"))
        self.prev_btn.setToolTip(t("editor.search_prev_tooltip"))
        self.next_btn.setToolTip(t("editor.search_next_tooltip"))
        self.close_btn.setToolTip(t("editor.search_close_tooltip"))
        self.toggle_replace_btn.setToolTip(t("editor.search_toggle_replace_tooltip"))
        self.replace_input.setPlaceholderText(t("editor.replace_placeholder"))
        self.replace_one_btn.setText(t("editor.replace_one_label"))
        self.replace_one_btn.setToolTip(t("editor.replace_one_tooltip"))
        self.replace_all_btn.setText(t("editor.replace_all_label"))
        self.replace_all_btn.setToolTip(t("editor.replace_all_tooltip"))

    def eventFilter(self, obj, event):
        # 在 __init__ 期间 replace_input 还未创建就可能收到事件；用 getattr 保护
        replace_input = getattr(self, 'replace_input', None)
        if obj is not self.input and (replace_input is None or obj is not replace_input):
            return super().eventFilter(obj, event)
        if event.type() == event.Type.KeyPress:
            key = event.key()
            mods = event.modifiers()
            if key == Qt.Key.Key_Escape:
                self.close_search()
                return True
            if obj is self.input and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if mods & Qt.KeyboardModifier.ShiftModifier:
                    self._goto_prev()
                else:
                    self._goto_next()
                return True
            if obj is self.replace_input and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier):
                    self._replace_all()
                else:
                    self._replace_one()
                return True
            if obj is self.replace_input and (
                key == Qt.Key.Key_Backtab or
                (key == Qt.Key.Key_Tab and mods & Qt.KeyboardModifier.ShiftModifier)
            ):
                self.input.setFocus()
                self.input.selectAll()
                return True
            if obj is self.input and key == Qt.Key.Key_Tab and not (
                mods & Qt.KeyboardModifier.ShiftModifier
            ) and not self.replace_row_widget.isHidden():
                self.replace_input.setFocus()
                self.replace_input.selectAll()
                return True
            if key == Qt.Key.Key_F3:
                if mods & Qt.KeyboardModifier.ShiftModifier:
                    self._goto_prev()
                else:
                    self._goto_next()
                return True
        return super().eventFilter(obj, event)

    def set_target(self, target):
        if self.editor is target:
            return
        self._debounce.stop()
        self.editor.set_search_selections([])
        self.editor.textChanged.disconnect(self._on_document_changed)
        self.editor = target
        target.textChanged.connect(self._on_document_changed)
        self._matched_revision = -1
        self._matches.clear()
        self._set_replace_visible(False)

    def _toggle_replace_row(self):
        if isinstance(self.editor, MarkdownBrowser):
            self.replace_requested.emit()
            return
        self._set_replace_visible(self.replace_row_widget.isHidden())

    def _set_replace_visible(self, visible: bool):
        self.replace_row_widget.setVisible(visible)
        self.toggle_replace_btn.setText("▾" if visible else "▸")

    def open_search(self, with_replace: bool = False, *, seed_selection=True):
        # 用编辑器当前选中文本作为初始查找内容（若存在且单行）
        cursor = self.editor.textCursor()
        seed = ""
        if seed_selection and cursor.hasSelection():
            sel = cursor.selectedText()
            # Qt 用 U+2029 段落分隔符表示换行，过滤多行选中
            if '\u2029' not in sel and 0 < len(sel) <= 200:
                seed = sel
        self.show()
        if with_replace:
            self._set_replace_visible(True)
        if seed:
            self.input.setText(seed)
            self.input.selectAll()
        self.input.setFocus()
        self.input.selectAll()
        self._update_matches(reset_current=True)

    def close_search(self):
        self._debounce.stop()
        self._matches.clear()
        self._supplementary_positions = array('I')
        self._matched_revision = -1
        self.hide()
        self.editor.set_search_selections([])
        self.editor.setFocus()

    def _on_text_changed(self, _text):
        self._select_on_update = True
        self._debounce.start()

    def _on_document_changed(self):
        if not self.isHidden():
            # A preview refit must not reset the pending user query or its deadline.
            if (isinstance(self.editor, MarkdownBrowser)
                    and self._debounce.isActive() and self._select_on_update):
                return
            self._select_on_update = False
            self._debounce.start()

    def _on_debounce_timeout(self):
        self._update_matches(reset_current=True, select_current=self._select_on_update)

    def _flush_pending(self, *, select_current=True):
        """有未生效的防抖更新时立即执行（Enter 跳转/替换前调用，保证结果不滞后）"""
        if self._debounce.isActive() or self._matched_revision != self.editor.document().revision():
            self._debounce.stop()
            self._update_matches(reset_current=True, select_current=select_current)

    def _build_pattern(self, query):
        if not query:
            return None
        flags = 0 if self.case_btn.isChecked() else re.IGNORECASE
        if self.regex_btn.isChecked():
            try:
                return re.compile(query, flags)
            except re.error:
                return None
        pattern = re.escape(query)
        if self.word_btn.isChecked():
            pattern = r'\b' + pattern + r'\b'
        try:
            return re.compile(pattern, flags)
        except re.error:
            return None

    def _update_matches(self, reset_current: bool, select_current: bool = True):
        self._debounce.stop()  # 显式更新后取消排队中的防抖触发
        self._select_on_update = False
        query = self.input.text()
        text = self.editor.toPlainText()
        self._matched_revision = self.editor.document().revision()
        pattern = self._build_pattern(query)

        self._matches = []
        self._supplementary_positions = array('I')
        if pattern and text:
            self._matches = [m for m in pattern.finditer(text) if m.end() > m.start()]
            if self._matches and not text.isascii():
                self._supplementary_positions = array('I', (
                    m.start() for m in re.finditer(r'[\U00010000-\U0010ffff]', text)))

        if not self._matches:
            self._current = -1
        elif reset_current:
            cursor_pos = self.editor.textCursor().selectionStart()
            next_index = bisect_left(self._matches, cursor_pos,
                                     key=lambda m: self._qt_position(m.start()))
            self._current = next_index % len(self._matches)
        else:
            if self._current < 0 or self._current >= len(self._matches):
                self._current = 0

        self._refresh_highlights()
        if select_current and self._current >= 0:
            self._scroll_to_current()
        self._update_count()
        self._update_input_validity(query, pattern)

    # 高亮条数上限：每个高亮是一个 QTextCursor + ExtraSelection，
    # 大文件搜 "e" 能命中上万，全建出来 GUI 直接冻住。超限时只高亮
    # 当前命中前后一个窗口；计数标签仍显示全部命中数。
    _MAX_HIGHLIGHTS = 500

    def _qt_position(self, offset):
        # Qt counts two UTF-16 units for each preceding supplementary character.
        return offset + bisect_left(self._supplementary_positions, offset)

    def _select_match(self, cursor, match):
        cursor.setPosition(self._qt_position(match.start()))
        cursor.setPosition(self._qt_position(match.end()), QTextCursor.MoveMode.KeepAnchor)

    def _refresh_highlights(self):
        selections = []
        all_match_color = QColor(self.theme.get('search_match_bg', '#5a4a1a'))
        current_match_color = QColor(self.theme.get('search_current_bg', '#c89020'))
        text_color = QColor(self.theme.get('text', '#eaeaea'))
        match_fg = readable_color(text_color, all_match_color)
        current_fg = readable_color(text_color, current_match_color)

        lo, hi = 0, len(self._matches)
        if hi > self._MAX_HIGHLIGHTS:
            center = self._current if self._current >= 0 else 0
            lo = max(0, min(center - self._MAX_HIGHLIGHTS // 2,
                            hi - self._MAX_HIGHLIGHTS))
            hi = lo + self._MAX_HIGHLIGHTS

        doc = self.editor.document()
        for i in range(lo, hi):
            sel = QTextEdit.ExtraSelection()
            fmt = QTextCharFormat()
            fmt.setBackground(current_match_color if i == self._current else all_match_color)
            fmt.setForeground(current_fg if i == self._current else match_fg)
            sel.format = fmt
            cur = QTextCursor(doc)
            self._select_match(cur, self._matches[i])
            sel.cursor = cur
            selections.append(sel)
        self.editor.set_search_selections(selections)

    def _scroll_to_current(self):
        if self._current < 0 or not self._matches:
            return
        cur = QTextCursor(self.editor.document())
        self._select_match(cur, self._matches[self._current])
        if isinstance(self.editor, MarkdownBrowser):
            self.editor.reveal_match(cur)
        self.editor.setTextCursor(cur)
        self.editor.ensureCursorVisible()

    def _goto_next(self):
        self._navigate_match(backwards=False)

    def _goto_prev(self):
        self._navigate_match(backwards=True)

    def _navigate_match(self, *, backwards):
        self._flush_pending(select_current=False)
        if not self._matches:
            return
        cursor = self.editor.textCursor()
        position = cursor.selectionStart() if backwards else cursor.selectionEnd()
        index = bisect_left(self._matches, position, key=lambda m: self._qt_position(m.start()))
        self._current = ((index - 1) if backwards else index) % len(self._matches)
        self._refresh_highlights()
        self._scroll_to_current()
        self._update_count()

    def _clear_replacement_error(self):
        self.replace_input.setToolTip("")
        self.replace_input.setStyleSheet("")

    def _valid_replacement(self, template, match):
        self._clear_replacement_error()
        if not self.regex_btn.isChecked():
            return True
        try:
            match.expand(template)
        except (re.error, IndexError) as exc:
            self.replace_input.setToolTip(str(exc))
            color = self.theme.get('error', '#ef4444')
            self.replace_input.setStyleSheet(f"QLineEdit {{ border: 1px solid {color}; }}")
            return False
        return True

    def _replace_one(self):
        """替换当前命中，再跳到下一个；无命中时仅触发一次匹配"""
        if self.editor.isReadOnly():
            return
        self._flush_pending()
        if not self._matches or self._current < 0:
            self._update_matches(reset_current=True)
            return
        match = self._matches[self._current]
        doc = self.editor.document()
        template = self.replace_input.text()
        if not self._valid_replacement(template, match):
            return
        new_text = match.expand(template) if self.regex_btn.isChecked() else template

        edit_cursor = QTextCursor(doc)
        edit_cursor.beginEditBlock()
        try:
            self._select_match(edit_cursor, match)
            edit_cursor.insertText(new_text)
        finally:
            edit_cursor.endEditBlock()

        # 文本变了，重算匹配；下一次 _update_matches 会按光标位置定位到下一个
        # 把光标挪到替换文本末尾，确保 reset_current=True 时选到后续匹配
        self.editor.setTextCursor(edit_cursor)
        self._update_matches(reset_current=True)
        # 焦点回到替换输入框，方便连按 Enter
        self.replace_input.setFocus()

    def _replace_all(self):
        if self.editor.isReadOnly():
            return
        self._flush_pending()
        if not self._matches:
            return
        doc = self.editor.document()
        replacement = self.replace_input.text()
        if not self._valid_replacement(replacement, self._matches[0]):
            return
        regex = self.regex_btn.isChecked()

        edit_cursor = QTextCursor(doc)
        edit_cursor.beginEditBlock()
        try:
            # 反向遍历，避免位置偏移
            for match in reversed(self._matches):
                new_text = match.expand(replacement) if regex else replacement
                self._select_match(edit_cursor, match)
                edit_cursor.insertText(new_text)
        finally:
            edit_cursor.endEditBlock()

        self._update_matches(reset_current=True)
        self.replace_input.setFocus()

    def _update_count(self):
        if not self.input.text():
            self.count_label.setText("")
        elif not self._matches:
            self.count_label.setText(t("editor.search_no_results"))
        else:
            self.count_label.setText(f"{self._current + 1} / {len(self._matches)}")

    def _update_input_validity(self, query, pattern):
        # 正则模式下编译失败给出红色边框提示
        if query and self.regex_btn.isChecked() and pattern is None:
            invalid_color = self.theme.get('error', '#ef4444')
            self.input.setStyleSheet(
                f"QLineEdit {{ border: 1px solid {invalid_color}; }}"
                f"QLineEdit:focus {{ border: 1px solid {invalid_color}; }}"
            )
        else:
            self.input.setStyleSheet("")


class _PaneTabBar(QTabBar):
    """编辑窗格内的文件标签条（与终端标签同型的轻量版）。

    每个标签的 tabData 存该文件的绝对路径——路径以 tabData 为唯一事实来源，
    拖动重排时 Qt 会让 tabData 跟着标签走，天然不会错位（终端侧曾因平行
    列表与索引脱节踩过「串页」的坑，这里从设计上避开）。
    """

    # 右键菜单请求关闭一批标签（按路径，不按索引）
    close_paths_requested = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setExpanding(False)
        self.setDrawBase(False)
        self.setMovable(True)
        self.setUsesScrollButtons(True)
        self.setElideMode(Qt.TextElideMode.ElideMiddle)

    def install_close_button(self, idx: int):
        """给第 idx 个标签装自定义 × 按钮。

        不用 setTabsClosable：Fusion/QSS 组合下内置关闭按钮不受
        `::close-button { image }` 控制、渲染不出图标。自定义按钮点击时
        按 sender 现场解析索引（标签可拖动重排，闭包捕获的索引会过期）。
        """
        btn = QPushButton("×", self)
        btn.setFixedSize(16, 16)
        btn.clicked.connect(lambda _=False, b=btn: self._emit_close_for(b))
        self.setTabButton(idx, QTabBar.ButtonPosition.RightSide, btn)

    def _emit_close_for(self, btn):
        for i in range(self.count()):
            if self.tabButton(i, QTabBar.ButtonPosition.RightSide) is btn:
                self.tabCloseRequested.emit(i)
                return

    def mouseReleaseEvent(self, event):
        # 中键点击关闭标签（与终端/浏览器一致的肌肉记忆）
        if event.button() == Qt.MouseButton.MiddleButton:
            idx = self.tabAt(event.pos())
            if idx >= 0:
                self.tabCloseRequested.emit(idx)
                return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):     # noqa: N802 — Qt 回调
        """标签右键菜单：关闭 / 关闭其他 / 关闭左侧 / 关闭右侧。

        发的是**路径**而不是索引：批量关闭时索引会随着每次删除往前挪，
        按索引做必然错位；tabData 里的路径是这条标签栏的唯一事实来源
        （拖动重排时 Qt 让 tabData 跟着标签走）。
        """
        idx = self.tabAt(event.pos())
        if idx < 0:
            super().contextMenuEvent(event)
            return
        paths = [self.tabData(i) for i in range(self.count())]
        menu = QMenu(self)
        act_close = menu.addAction(t("tab.close"))
        act_others = menu.addAction(t("tab.close_others"))
        menu.addSeparator()
        act_left = menu.addAction(t("tab.close_left"))
        act_right = menu.addAction(t("tab.close_right"))

        left = [p for p in paths[:idx] if p]
        right = [p for p in paths[idx + 1:] if p]
        others = left + right
        act_others.setEnabled(bool(others))
        act_left.setEnabled(bool(left))
        act_right.setEnabled(bool(right))

        chosen = menu.exec(event.globalPos())
        if chosen is None:
            return
        if chosen is act_close:
            target = [paths[idx]] if paths[idx] else []
        elif chosen is act_others:
            target = others
        elif chosen is act_left:
            target = left
        else:
            target = right
        if target:
            self.close_paths_requested.emit(target)


@dataclass
class _FileBuffer:
    document: QTextDocument
    original: str
    encoding: str
    eol: str
    disk_hash: str | None
    backup_hash: str | None
    dirty: bool
    cursor: QTextCursor
    scroll: int
    backup_pending: bool = False


class FileEditorWidget(QWidget):
    """文件编辑器组件"""

    # 「Markdown 默认预览」进程级开关（主窗口按配置装上，菜单切换时改写）：
    # False = 点开 .md 停在源码视图（v1.31.1 起的默认）；True = 小于
    # _MD_AUTO_PREVIEW_MAX_BYTES 的 .md 打开即进渲染预览
    MD_DEFAULT_PREVIEW = False

    # 信号
    remote_sync_retry = pyqtSignal(str)
    remote_sync_compare = pyqtSignal(str)
    remote_sync_resolved = pyqtSignal(str, str)
    remote_save_requested = pyqtSignal(str, object)
    remote_file_closed = pyqtSignal(str)
    remote_file_loaded = pyqtSignal(str, str)
    file_saved = pyqtSignal(str)  # 文件保存信号
    editor_closed = pyqtSignal()  # 编辑器关闭信号
    split_h_requested = pyqtSignal()  # 请求左右分屏（并排）
    split_v_requested = pyqtSignal()  # 请求上下分屏
    move_left_requested = pyqtSignal()  # 与左侧窗格交换位置
    move_up_requested = pyqtSignal()  # 与上方窗格交换位置
    pane_focused = pyqtSignal()  # 本窗格获得焦点 / 被点击
    ai_completion_toggled = pyqtSignal(bool)  # 用户在标题栏切换 AI 补全开关

    def __init__(self, theme: dict = None, parent=None):
        super().__init__(parent)
        self.theme = theme or {}
        self._remote_sync_states = {}
        self._remote_locations = {}
        self._recovery_slots = {}
        self.destroyed.connect(self._recovery_slots.clear)
        self._previous_recovery_slots = {}
        self.destroyed.connect(self._previous_recovery_slots.clear)
        self._buffers = {}
        self._preview_path = None
        self._current_file = None
        self._original_content = ""  # 保存原始内容用于比较
        self._baseline_length = 0
        # is_modified 的增量判定：基准 revision（装载/保存时的 document().revision()）
        # + 按 revision 缓存的比较结果，避免每次击键都 toPlainText() 整份缓冲区
        self._baseline_revision = -1
        self._mod_cache = (-1, False)
        # 文件原始行尾（"\n" / "\r\n"），保存时按此写回；新建文件 LF
        self._file_eol = "\n"
        # 文件树里被删除（on_path_deleted 通知）：标题打标记，不弹模态；
        # 缓冲区保留，下次保存重建
        self._file_missing = False
        # 正在装载文件：此期间 _original_content 已指向新文件、而缓冲区尚未填好，
        # 任何自动保存都必须让路（否则会把空/旧内容写进新文件）。见 open_file。
        self._loading = False
        self._confirming_file_close = False
        self._highlighter = None
        self._in_image_mode = False  # 当前显示的是否是图片预览
        self._image_pixmap: QPixmap | None = None  # 原始未缩放的 QPixmap
        # 预览渲染使用独立文档。任务框和图片操作只通过源码光标修改。
        self._missing_images = {}
        self._reading_resume = None
        self._reading_style = {'width': 940, 'lines': 158, 'spacing': 60}
        self._md_back = []
        self._md_forward = []
        self._global_wrap = False
        self._md_wrap = 'inherit'
        self._md_preview_supported = False  # 当前文件是否为 Markdown
        self._html_preview_supported = False  # 当前文件是否为 HTML（预览走系统浏览器）
        self._in_md_preview = False         # 当前是否显示渲染预览页
        self._md_img_cache = {}             # 预览图片解码/缩放缓存 {(path, mtime, w): QImage}
        self._md_has_images = False         # 上次预览渲染的文档是否含内嵌图片
        # 多窗格分屏：是否高亮当前活动窗格（仅在 >1 窗格时由 EditorArea 打开）
        self._is_active = False
        self._show_active_indicator = False
        # 编辑器字号（pt）。与终端联动，由 EditorArea.set_editor_font_size 统一驱动。
        # 注意：必须写进编辑器自己的 QSS（见 _apply_theme），否则会被主窗口 GUI 字号的
        # app 级 `QWidget { font-size }` 样式表盖过——QSS 字号优先级高于 setFont()。
        self._editor_point_size = 12

        # --- 外部文件变更检测 ---
        self._file_watcher = QFileSystemWatcher(self)
        self._file_watcher.fileChanged.connect(self._on_watched_file_changed)
        self._known_mtime: float | None = None
        self._disk_content_hash: str | None = None
        self._disk_content_path: str | None = None
        # 自身 save 后短暂屏蔽 watcher 触发，避免「自己写自己的文件」也弹"重载"
        # 最近一次保存写下的字节 sha1：watcher 据此识别"这是我自己的保存"，
        # 取代旧的时间窗屏蔽（旧法会漏掉保存后短时间内真实的外部改动）。
        self._last_saved_hash: str | None = None
        # 用于去抖：rename 类保存会先收到 deleted 再 created
        self._external_change_timer: QTimer | None = None

        # 打开时检测到的文件编码（utf-8 / utf-8-sig / gb18030 / latin-1），
        # 保存时按它写回；新建（另存为）文件默认 utf-8
        self._file_encoding = "utf-8"

        # --- 自动保存（崩溃恢复）---
        # 周期检查未保存修改并写入 ~/.smart_terminal_autosave/；
        # 同一窗格切换标签后也要重试尚未写成功的后台草稿
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setInterval(_AUTOSAVE_INTERVAL_MS)
        self._autosave_timer.timeout.connect(self._flush_recovery)

        # markdown 预览视口 resize 防抖：停止变宽 200ms 后重渲染重算大图缩放
        self._focus_dialog = None
        self._outline_refresh = QTimer(self)
        self._outline_refresh.setSingleShot(True)
        self._outline_refresh.timeout.connect(self._populate_outline)
        self._md_split = False
        self._md_snapshot = []
        self._md_pending_edits = []
        self._md_ratio = None
        self._md_save_ratio = QTimer(self)
        self._md_save_ratio.setSingleShot(True)
        self._md_save_ratio.timeout.connect(self._save_md_ratio)
        self._md_follow_pending = False
        self._md_follow = QTimer(self)
        self._md_follow.setSingleShot(True)
        self._md_follow.timeout.connect(self._follow_source)
        self._md_lines = None
        self._md_adjust = QTimer(self)
        self._md_adjust.setSingleShot(True)
        self._md_adjust.timeout.connect(self._apply_md_scroll)
        self._md_render_ms = 0
        self._md_last_full_edit = False
        self._md_live = QTimer(self)
        self._md_live.setSingleShot(True)
        self._md_live.timeout.connect(self._refresh_live_preview)
        self._md_refit_timer = QTimer(self)
        self._md_refit_timer.setSingleShot(True)
        self._md_refit_timer.setInterval(200)
        self._md_refit_timer.timeout.connect(self._md_refit_tick)
        self._md_tables = []
        self._md_last_render_width = -1  # 上次预览渲染时的视口宽（重渲染判据）
        # 上次写入备份的内容指纹：内容没变就不重复写盘
        self._last_autosave_hash: str | None = None

        self._setup_ui()
        self._setup_shortcuts()
        self._apply_theme()

    def _setup_ui(self):
        """设置 UI"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 标题栏
        self.header = QFrame()
        self.header.setFixedHeight(36)
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(10, 0, 10, 0)
        header_layout.setSpacing(4)

        # 文件名标签
        self.file_label = QLabel(t("editor.no_file"))
        self.file_label.setStyleSheet("font-weight: bold;")
        # 远程文件会把 "· [remote] host:/很长的/路径" 追加到这里。若让标签按文字
        # 首选宽度参与布局，长标题会把整个编辑窗格 / 外层 splitter 撑宽、挤压终端，
        # 表现为「打开某些文件后窗口宽度变了」。Ignored 水平策略 = 布局给多少用多少、
        # 不因文字变长而要求更宽；超出部分裁掉（文件名在最前，不影响辨认）。
        self.file_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred,
        )
        self.file_label.setMinimumWidth(0)
        header_layout.addWidget(self.file_label, 1)

        # 修改状态指示
        self.modified_label = QLabel("")
        self.modified_label.setStyleSheet("color: #f59e0b;")
        header_layout.addWidget(self.modified_label)
        self.sync_label = QLabel('')
        self.sync_label.hide()
        header_layout.addWidget(self.sync_label)
        self.sync_retry_btn = QPushButton(t('remote.sync_retry'))
        self.sync_retry_btn.hide()
        self.sync_retry_btn.clicked.connect(self._retry_remote_sync)
        header_layout.addWidget(self.sync_retry_btn)

        # 不再 addStretch：file_label 已用 stretch=1 占满中间空间，按钮自然靠右。

        # Markdown 预览开关（仅 .md 文件显示）：勾选 = 渲染预览，取消 = 源码编辑
        self.md_btn = QPushButton("◎")
        self.md_btn.setFixedSize(26, 26)
        self.md_btn.setCheckable(True)
        self.md_btn.setToolTip(t("editor.md_preview_tooltip"))
        self.md_btn.clicked.connect(self._on_preview_btn_clicked)
        self.md_btn.setVisible(False)
        self._nav_buttons = self._make_nav_buttons(header_layout)
        self.read_btn = QPushButton("⛶")
        self.read_btn.clicked.connect(self._focus_reading)
        self.follow_btn = QPushButton("↕")
        self.follow_btn.setCheckable(True)
        self.follow_btn.setChecked(True)
        self.follow_btn.toggled.connect(self._queue_follow)
        self.outline_btn = QPushButton("☰")
        self.live_btn = QPushButton("◫")
        self.live_btn.setCheckable(True)
        self.outline_btn.clicked.connect(self._show_outline)
        self.live_btn.clicked.connect(self._set_live_preview)
        for button, label in ((self.read_btn, 'editor.focus'), (self.follow_btn, 'editor.follow'),
                              (self.outline_btn, 'editor.outline'), (self.live_btn, 'editor.live')):
            button.setFixedSize(26, 26)
            button.setToolTip(t(label))
            button.hide()
            header_layout.addWidget(button)
        header_layout.addWidget(self.md_btn)

        # AI 行内补全开关（灰字建议，Tab 接受 / Esc 取消）
        # 用文字字形 ✦ 而非 emoji：emoji 是彩色位图，不随 QSS 配色，和相邻按钮不协调
        self.ai_btn = QPushButton("✦")
        self.ai_btn.setFixedSize(26, 26)
        self.ai_btn.setCheckable(True)
        self.ai_btn.setToolTip(t("editor.ai_toggle_tooltip"))
        self.ai_btn.clicked.connect(
            lambda checked: self.ai_completion_toggled.emit(bool(checked))
        )
        header_layout.addWidget(self.ai_btn)

        # 左右分屏按钮（并排查看不同文件）
        self.split_h_btn = QPushButton("◫")
        self.split_h_btn.setFixedSize(26, 26)
        self.split_h_btn.setToolTip(t("editor.split_h_tooltip"))
        self.split_h_btn.clicked.connect(self.split_h_requested.emit)
        header_layout.addWidget(self.split_h_btn)

        # 上下分屏按钮
        self.split_v_btn = QPushButton("⊟")
        self.split_v_btn.setFixedSize(26, 26)
        self.split_v_btn.setToolTip(t("editor.split_v_tooltip"))
        self.split_v_btn.clicked.connect(self.split_v_requested.emit)
        header_layout.addWidget(self.split_v_btn)

        self.more_btn = QPushButton('…')
        self.more_btn.setFixedSize(26, 26)
        self.more_btn.setToolTip(t('editor.more'))
        self.more_btn.clicked.connect(self._more_actions)
        self.more_btn.hide()
        header_layout.addWidget(self.more_btn)

        # 关闭按钮
        self.close_btn = QPushButton("×")
        self.close_btn.setFixedSize(26, 26)
        self.close_btn.setToolTip(t("editor.close_tooltip"))
        self.close_btn.clicked.connect(self._close_editor)
        header_layout.addWidget(self.close_btn)

        layout.addWidget(self.header)

        # 窗格内文件标签条：同一窗格里打开的文件各占一个标签（VS Code 编辑器组
        # 模式，与分屏正交组合）。仅 ≥2 个文件时显示——单文件时界面与原来
        # 完全一致，不多占一行。切换/关闭标签复用 open_file/_close_editor
        # 的既有机制（脏缓冲提示、视图状态记忆、崩溃恢复备份都天然生效）。
        self._tab_guard = False   # 程序性改动 currentIndex 时屏蔽 currentChanged
        self.tab_bar = _PaneTabBar()
        self.tab_bar.setVisible(False)
        self.tab_bar.currentChanged.connect(self._on_file_tab_changed)
        self.tab_bar.tabCloseRequested.connect(self._on_file_tab_close_requested)
        self.tab_bar.tabBarDoubleClicked.connect(self._pin_preview_tab)
        self.tab_bar.close_paths_requested.connect(self._close_tab_paths)
        layout.addWidget(self.tab_bar)

        # 编辑器
        self.editor = CodeEditor()
        self._format_bar = QFrame(self.editor.viewport())
        self._format_bar.hide()
        self._format_buttons = {}
        tools = QHBoxLayout(self._format_bar)
        tools.setContentsMargins(3, 3, 3, 3)
        tools.setSpacing(1)
        for name, label in [('bold', 'B'), ('italic', 'I'), ('strike', 'S̶'), ('inline_code', '<>'),
                            ('add_link', '↗'), ('task', '☑'), ('fence', '{ }')]:
            button = QPushButton(label)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setFixedSize(28, 25)
            button.clicked.connect(lambda checked, n=name: markdown_editing.format_selection(self.editor, n))
            tools.addWidget(button)
            self._format_buttons[name] = button
        self._format_timer = QTimer(self)
        self._format_timer.setSingleShot(True)
        self._format_timer.timeout.connect(self._show_format_bar)
        self.editor.selectionChanged.connect(self._queue_format_bar)
        self.editor.verticalScrollBar().valueChanged.connect(self._format_bar.hide)
        self.editor.horizontalScrollBar().valueChanged.connect(self._format_bar.hide)
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.textChanged.connect(self._on_text_changed)
        # 点击 / 聚焦编辑器 → 通知 EditorArea 把本窗格设为活动窗格
        self.editor.installEventFilter(self)
        # 右键菜单 / 快捷键的分屏请求 → 转发为本窗格的分屏信号
        self.editor.split_h_requested.connect(self.split_h_requested.emit)
        self.editor.split_v_requested.connect(self.split_v_requested.emit)
        # 关闭当前分屏 → 走与关闭按钮相同的路径（含未保存提示）
        self.editor.close_split_requested.connect(self._close_editor)
        # 移动分屏 → 转发为本窗格的移动信号
        self.editor.move_left_requested.connect(self.move_left_requested.emit)
        self.editor.move_up_requested.connect(self.move_up_requested.emit)

        # 设置等宽字体；默认字号与终端一致（12pt），保证两者字号联动。
        self.editor.setFont(default_editor_font())

        # 设置 Tab 宽度为 4 个空格
        font_metrics = self.editor.fontMetrics()
        self.editor.setTabStopDistance(4 * font_metrics.horizontalAdvance(' '))

        # 查找栏（默认隐藏，Cmd+F 唤出）
        self.search_bar = _SearchBar(self.editor, self.theme, self)
        self.search_bar.replace_requested.connect(self._open_search_with_replace)
        layout.addWidget(self.search_bar)

        # 用 QStackedWidget 在 "文本编辑器" 和 "图片预览" 之间切换
        self._stack = QStackedWidget()
        self._edit_splitter = QSplitter(Qt.Orientation.Horizontal)
        # Two views of one buffer share a user-adjustable width ratio.
        self._edit_splitter.setProperty('linkedEditorViews', True)
        self._edit_splitter.setChildrenCollapsible(False)
        self._edit_splitter.addWidget(self.editor)
        self._edit_splitter.splitterMoved.connect(self._remember_md_ratio)
        self.editor.verticalScrollBar().valueChanged.connect(self._queue_follow)
        self._stack.addWidget(self._edit_splitter)  # index 0

        # 图片预览页：QScrollArea 包一个 QLabel，按视口大小等比缩放，不放大原图
        self._image_scroll = QScrollArea()
        self._image_scroll.setWidgetResizable(True)
        self._image_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image_scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._image_label = QLabel()
        self._image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored
        )
        self._image_label.setText("")
        # 图片预览右键菜单：复制到剪贴板 / 另存为
        self._image_label.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._image_label.customContextMenuRequested.connect(self._show_image_context_menu)
        self._image_scroll.setWidget(self._image_label)
        # 点击图片预览区也把本窗格设为活动窗格
        self._image_scroll.viewport().installEventFilter(self)
        # ScrollArea 的空白处也允许右键弹同样的菜单
        self._image_scroll.viewport().setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self._image_scroll.viewport().customContextMenuRequested.connect(
            self._show_image_context_menu
        )
        self._stack.addWidget(self._image_scroll)  # index 1

        # Markdown 渲染预览页：只读 QTextBrowser + Qt 原生 setMarkdown（GitHub 方言）。
        # 安全性：预览有自己独立的 QTextDocument，与编辑器缓冲区完全隔离，
        # 只做「源文本 → 预览」单向渲染，保存路径仍只序列化编辑器缓冲区原文，
        # 勾选任务、修复图片等显式操作通过源码光标修改，支持撤销。
        self._md_browser = MarkdownBrowser()
        self._md_browser.tables = self._md_tables
        self._md_browser.setFrameShape(QFrame.Shape.NoFrame)
        # 不让浏览器自己跳转（防止预览页被导航到别的文档）；
        # 相对 Markdown 链接留在当前窗格，仅 HTTP(S) 交给系统浏览器。
        self._md_browser.setOpenLinks(False)
        self._md_browser.setOpenExternalLinks(False)
        self._md_browser.imageRequested.connect(self._view_md_image)
        self._image_timer = QTimer(self)
        self._image_timer.setSingleShot(True)
        self._image_timer.timeout.connect(self._load_visible_images)
        self._image_rows = []
        self._md_browser.verticalScrollBar().valueChanged.connect(self._queue_visible_images)
        self._fold_cursors = {}
        self._md_browser.foldChanged.connect(self._remember_fold)
        self._md_browser.sectionsChanged.connect(self._queue_visible_images)
        self._md_browser.taskRequested.connect(self._toggle_md_task)
        self._md_browser.task_progress.clicked.connect(self._next_pending_task)
        self._md_browser.undoRequested.connect(self._preview_undo)
        self._md_browser.navigate.connect(self._navigate_md)
        self._md_browser.anchorClicked.connect(self._on_md_link_clicked)
        # 预览只读、每次重渲染都整篇重建：撤销栈纯属白记（大文档上还要
        # 为后处理的每次编辑分配撤销条目）
        self._md_browser.document().setUndoRedoEnabled(False)
        # 点击预览区也把本窗格设为活动窗格
        self._md_browser.viewport().installEventFilter(self)
        # 预览页右键菜单：Qt 默认只有复制/全选，这里在其后追加与源码页
        # 一致的分屏/移动等窗格级动作（否则预览状态下无法从右键菜单分屏）
        self._md_browser.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._md_browser.customContextMenuRequested.connect(self._show_md_context_menu)
        # 代码块语法高亮：常驻挂在预览文档上，随每次 setMarkdown 自动重跑
        self._md_code_highlighter = _MdCodeHighlighter(self._md_browser.document(), self.theme)
        page = QWidget()
        self._preview_layout = QVBoxLayout(page)
        self._preview_layout.setContentsMargins(0, 0, 0, 0)
        self._preview_layout.addWidget(self._md_browser)
        self._stack.addWidget(page)  # index 2
        self._md_browser.sourceRequested.connect(self._locate_source)
        self._md_browser.copyRequested.connect(self._copy_md_code)

        self._reading_row = QHBoxLayout()
        self._reading_row.setSpacing(0)
        self.outline = HeadingPanel()
        self.outline.jump.connect(self._jump_heading)
        self.outline.tree.moved.connect(self._drag_section)
        self.outline.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.outline.tree.customContextMenuRequested.connect(self._section_menu)
        self._reading_row.addWidget(self.outline)
        self._reading_row.addWidget(self._stack, 1)
        layout.addLayout(self._reading_row, 1)
        self._md_browser.verticalScrollBar().valueChanged.connect(self._mark_heading)
        self.editor.verticalScrollBar().valueChanged.connect(self._mark_heading)
        self.editor.cursorPositionChanged.connect(self._mark_heading)
        outline_escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.outline)
        outline_escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        outline_escape.activated.connect(self._show_outline)

    def _queue_format_bar(self):
        self._format_bar.hide()
        self._format_timer.stop()
        if self._md_preview_supported and self.editor.textCursor().hasSelection():
            self._format_timer.start(180)

    def _show_format_bar(self):
        editor = self.editor
        if (not self._md_preview_supported or not editor.hasFocus() or not editor.isVisible()
                or not editor.textCursor().hasSelection() or editor.isReadOnly()):
            return
        if QApplication.mouseButtons():
            self._format_timer.start(120)
            return
        rect = editor.cursorRect()
        viewport = editor.viewport()
        if not rect.intersects(viewport.rect()):
            return
        shown = False
        for name, shortcut in markdown_editing.format_actions():
            button = self._format_buttons[name]
            visible = markdown_editing.can_format(editor, name)
            button.setVisible(visible)
            button.setToolTip(t('editor.' + name) + '  ' + shortcut)
            shown |= visible
        if not shown:
            return
        bar = self._format_bar
        bar.adjustSize()
        x = min(rect.left() - bar.width() // 2, viewport.width() - bar.width())
        anchor = editor.textCursor()
        anchor.setPosition(anchor.anchor())
        other = editor.cursorRect(anchor)
        above = min(rect.top(), other.top()) - bar.height() - 5
        below = max(rect.bottom(), other.bottom()) + 5
        if bar.width() > viewport.width() or (above < 0 and below + bar.height() > viewport.height()):
            return
        bar.move(max(0, x), above if above >= 0 else below)
        bar.show()
        bar.raise_()

    def _setup_shortcuts(self):
        """设置快捷键"""
        # Cmd+S / Ctrl+S 保存
        # 必须限定为 WidgetWithChildrenShortcut：否则多窗格分屏时每个窗格都注册一个
        # 窗口级 Save 快捷键，Qt 判为「歧义」(activatedAmbiguously) 而不触发 save，
        # 表现为 Cmd+S 在分屏后失效。限定到本窗格焦点即只存当前编辑的窗格。
        save_shortcut = QShortcut(QKeySequence.StandardKey.Save, self)
        save_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        save_shortcut.activated.connect(self.save_file)

        # Cmd+/ / Ctrl+/ 切换注释：不能用 QShortcut——主窗口注册了同键位的全局
        # 「快捷键速查表」QAction，两者同时匹配时 Qt 判为歧义快捷键，双方都不触发
        # （表现为 .env 等文件里 Cmd+/ 无反应）。改在 eventFilter 的
        # ShortcutOverride 阶段声明由编辑器自行处理（见 eventFilter）。

        # Cmd+\ 左右分屏；Cmd+Shift+\ 上下分屏（与 VS Code 一致，作用于本窗格）
        split_h_sc = QShortcut(QKeySequence("Ctrl+\\"), self)
        split_h_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        split_h_sc.activated.connect(self.split_h_requested.emit)

        split_v_sc = QShortcut(QKeySequence("Ctrl+Shift+\\"), self)
        split_v_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        split_v_sc.activated.connect(self.split_v_requested.emit)

        # Cmd+Shift+M 切换 Markdown 源码/预览（VS Code 的 Cmd+Shift+V
        # 在本应用已被「上下分屏」占用，取 M=Markdown）
        md_toggle_sc = QShortcut(QKeySequence("Ctrl+Shift+M"), self)
        md_toggle_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        md_toggle_sc.activated.connect(self._toggle_md_preview)

        # Cmd+F / Ctrl+F 唤出查找栏
        find_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        find_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find_shortcut.activated.connect(self._open_search)

        # Cmd+H / Ctrl+H 唤出含替换的查找栏（与 VSCode / Sublime 一致）
        replace_shortcut = QShortcut(QKeySequence("Ctrl+H"), self)
        replace_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        replace_shortcut.activated.connect(self._open_search_with_replace)

        # Cmd+G / Ctrl+G 跳到下一个匹配；Shift+Cmd+G 跳到上一个
        find_next_shortcut = QShortcut(QKeySequence.StandardKey.FindNext, self)
        find_next_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find_next_shortcut.activated.connect(self._find_next_or_open)

        find_prev_shortcut = QShortcut(QKeySequence.StandardKey.FindPrevious, self)
        find_prev_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find_prev_shortcut.activated.connect(self._find_prev_or_open)

        # Esc 在编辑器有焦点时关闭查找栏（如果可见）
        esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.editor)
        esc_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        esc_shortcut.activated.connect(self._close_search_if_open)

        preview_escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self._md_browser)
        preview_escape.activated.connect(self._close_search_if_open)

        # 缩放快捷键已移至主窗口全局处理（避免 ambiguous shortcut 冲突）

    def _search_target(self):
        if self._md_split:
            # A window can retain local focus while macOS activates a menu or
            # another window. QApplication.focusWidget() can be None then.
            focus = self.window().focusWidget()
            if self.search_bar.isAncestorOf(focus):
                return self.search_bar.editor
            if focus is self._md_browser or self._md_browser.isAncestorOf(focus):
                return self._md_browser
            return self.editor
        return self._md_browser if self._in_md_preview else self.editor

    def _open_search(self):
        self.search_bar.set_target(self._search_target())
        self.search_bar.open_search()

    def _open_search_with_replace(self):
        if self._focus_dialog:
            self._focus_dialog.reject()
        keep_query = (not self.search_bar.isHidden()
                      and self.search_bar.editor is self._md_browser)
        if self._in_md_preview and not self._md_split:
            self._set_md_preview(False)
        self.search_bar.set_target(self.editor)
        self.search_bar.open_search(with_replace=True, seed_selection=not keep_query)

    def _find_next_or_open(self):
        self._find_in_view(False)

    def _find_prev_or_open(self):
        self._find_in_view(True)

    def _find_in_view(self, backwards):
        bar = self.search_bar
        if bar.isHidden() or not bar.input.text():
            self._open_search()
        else:
            bar._navigate_match(backwards=backwards)

    def _close_search_if_open(self):
        if self.editor._link_popup and self.editor._link_popup.isVisible():
            self.editor._hide_links()
        elif hasattr(self, 'search_bar') and not self.search_bar.isHidden():
            self.search_bar.close_search()
        elif self._format_bar.isVisible() or self._format_timer.isActive():
            self._format_timer.stop()
            self._format_bar.hide()
        elif self._focus_dialog:
            self._focus_dialog.reject()

    def _get_line_comment(self):
        """根据当前文件类型返回行注释前缀，无法识别时返回 None"""
        if not self._current_file:
            return None
        ext = Path(self._current_file).suffix.lower()
        name = Path(self._current_file).name.lower()

        # 点文件（无扩展名，suffix 为空）需按文件名匹配
        # 例如 .env / .env.local / .gitignore / .dockerignore
        if name == '.env' or name.startswith('.env.'):
            return '#'
        if name in ('.gitignore', '.dockerignore', '.gitattributes',
                    '.npmignore', '.editorconfig'):
            return '#'

        if ext == '.py':
            return '#'
        if ext in ('.sh', '.bash', '.zsh', '.ksh', '.fish') or \
                name in ('.bashrc', '.bash_profile', '.zshrc', '.profile', '.zprofile'):
            return '#'
        if ext in ('.yml', '.yaml'):
            return '#'
        if ext in ('.toml', '.ini', '.conf', '.cfg', '.properties'):
            return '#'
        if ext == '.dockerfile' or name == 'dockerfile' or name.startswith('dockerfile.'):
            return '#'
        if name in ('makefile', 'gnumakefile', 'bsdmakefile') or \
                name.startswith('makefile.') or ext in ('.mk', '.make'):
            return '#'
        if ext in ('.rb', '.r', '.pl', '.pm', '.tcl', '.awk'):
            return '#'
        if ext in ('.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx',
                   '.c', '.cpp', '.cc', '.cxx', '.h', '.hpp', '.hh',
                   '.java', '.cs', '.go', '.rs', '.swift', '.kt', '.kts',
                   '.scala', '.dart', '.php', '.m', '.mm'):
            return '//'
        if ext in ('.lua', '.sql', '.hs', '.elm', '.ada'):
            return '--'
        return None

    def _toggle_comment(self):
        """切换选中行的注释（VS Code 风格）

        - 无选区时作用于光标所在行
        - 选区跨多行时统一处理
        - 全部已注释 → 取消注释；否则 → 全部注释（注释插入在最小缩进位置）
        """
        prefix = self._get_line_comment()
        if not prefix:
            return

        editor = self.editor
        cursor = editor.textCursor()
        doc = editor.document()

        sel_start = cursor.selectionStart()
        sel_end = cursor.selectionEnd()
        had_selection = sel_start != sel_end

        start_block = doc.findBlock(sel_start)
        end_block = doc.findBlock(sel_end)
        # 若选区结束于行首，则不包含该行（与编辑器常见行为一致）
        if had_selection and sel_end == end_block.position() and end_block != start_block:
            end_block = end_block.previous()

        start_blk_num = start_block.blockNumber()
        end_blk_num = end_block.blockNumber()

        # 收集块内容
        block_infos = []
        b = start_block
        while b.isValid():
            block_infos.append((b.blockNumber(), b.text()))
            if b.blockNumber() == end_blk_num:
                break
            b = b.next()

        line_re = re.compile(r'^(\s*)' + re.escape(prefix) + r'(\s?)')

        all_commented = True
        has_non_empty = False
        min_indent = None

        for _, text in block_infos:
            if not text.strip():
                continue
            has_non_empty = True
            indent_len = len(text) - len(text.lstrip())
            if min_indent is None or indent_len < min_indent:
                min_indent = indent_len
            if not line_re.match(text):
                all_commented = False

        if not has_non_empty:
            all_commented = False
            min_indent = 0

        insert_text = prefix + ' '

        edit_cursor = QTextCursor(doc)
        edit_cursor.beginEditBlock()
        try:
            if all_commented:
                # 反向遍历，避免位置失效
                for blk_num, text in reversed(block_infos):
                    blk = doc.findBlockByNumber(blk_num)
                    if not blk.isValid():
                        continue
                    m = line_re.match(blk.text())
                    if not m:
                        continue
                    remove_start = blk.position() + len(m.group(1))
                    remove_len = len(prefix) + len(m.group(2))
                    edit_cursor.setPosition(remove_start)
                    edit_cursor.setPosition(remove_start + remove_len,
                                             QTextCursor.MoveMode.KeepAnchor)
                    edit_cursor.removeSelectedText()
            else:
                for blk_num, text in reversed(block_infos):
                    if not text.strip() and has_non_empty:
                        # 混合内容时跳过空行
                        continue
                    blk = doc.findBlockByNumber(blk_num)
                    if not blk.isValid():
                        continue
                    insert_pos = blk.position() + min(min_indent, len(blk.text()))
                    edit_cursor.setPosition(insert_pos)
                    edit_cursor.insertText(insert_text)
        finally:
            edit_cursor.endEditBlock()

        # 恢复选区/光标
        new_start_block = doc.findBlockByNumber(start_blk_num)
        new_end_block = doc.findBlockByNumber(end_blk_num)
        new_cursor = editor.textCursor()
        if had_selection and new_start_block.isValid() and new_end_block.isValid():
            new_cursor.setPosition(new_start_block.position())
            end_pos = new_end_block.position() + max(0, new_end_block.length() - 1)
            new_cursor.setPosition(end_pos, QTextCursor.MoveMode.KeepAnchor)
        elif new_start_block.isValid():
            col = sel_start - start_block.position()
            if all_commented:
                col = max(0, col - (len(prefix) + 1))
            else:
                if col >= (min_indent or 0):
                    col += len(insert_text)
            max_col = max(0, new_start_block.length() - 1)
            col = min(col, max_col)
            new_cursor.setPosition(new_start_block.position() + col)
        editor.setTextCursor(new_cursor)

    def set_font_family(self, family):
        font = content_font(default_editor_font(), family, self._editor_point_size)
        self.editor.setFont(font)
        self.editor.setTabStopDistance(4 * self.editor.fontMetrics().horizontalAdvance(' '))
        self.editor._update_viewport_margin()
        self.editor._line_number_area.resize(self.editor.line_number_area_width(),
                                            self.editor._line_number_area.height())

    def set_editor_point_size(self, point_size: int):
        """设置编辑器字号（pt）并落到 QSS，保证不被 GUI 字号的 app 级样式表盖过。

        同时更新 QFont（让 fontMetrics / tab 宽度等正确）与编辑器 QSS 的 font-size。
        由 EditorArea 统一调用，使所有窗格字号与终端联动。
        """
        point_size = max(6, min(48, int(point_size)))
        self._editor_point_size = point_size
        font = self.editor.font()
        if font.pointSize() != point_size:
            font.setPointSize(point_size)
            self.editor.setFont(font)
        # 重新套用编辑器 QSS（含 font-size），并按新字号重算 tab 宽度
        self._apply_theme()
        fm = QFontMetrics(font)
        self.editor.setTabStopDistance(4 * fm.horizontalAdvance(' '))
        # 预览页字号随缩放变化后重渲染，确保标题等相对字号按新基准换算
        if self._in_md_preview:
            self._render_md_preview()

    def _zoom_in(self):
        """放大字体"""
        self.set_editor_point_size(self._editor_point_size + 1)

    def _zoom_out(self):
        """缩小字体"""
        self.set_editor_point_size(self._editor_point_size - 1)

    def _apply_theme(self):
        """应用主题"""
        bg_dark = self.theme.get('bg_dark', '#1a1a2e')
        bg_medium = self.theme.get('bg_medium', '#16213e')
        text = self.theme.get('text', '#eaeaea')
        text_dim = self.theme.get('text_dim', '#888888')
        border = self.theme.get('border', '#3d3d5c')
        accent = self.theme.get('accent', '#667eea')

        self.setStyleSheet(f"""
            QWidget {{
                background-color: {bg_dark};
                color: {text};
            }}
        """)

        # 活动窗格高亮：多窗格分屏时给活动窗格的标题栏加一道 accent 底边
        if self._show_active_indicator and self._is_active:
            header_border = f"border-bottom: 2px solid {accent};"
        else:
            header_border = f"border-bottom: 1px solid {border};"

        self.header.setStyleSheet(f"""
            QFrame {{
                background-color: {bg_medium};
                {header_border}
            }}
            QLabel {{
                color: {text};
            }}
            QPushButton {{
                background-color: {accent};
                color: white;
                border: none;
                border-radius: 4px;
                font-size: 12px;
            }}
            QPushButton:hover {{
                background-color: {self.theme.get('accent_hover', '#7a8efa')};
            }}
            QPushButton:disabled {{
                background-color: #3d3d5c;
                color: #666;
            }}
        """)

        # 窗格内文件标签条：与终端标签同风格（当前标签 accent 底边高亮）。
        # 关闭按钮是自定义 QPushButton（见 _PaneTabBar.install_close_button），
        # 样式跟着本条 QSS 走。
        self.tab_bar.setStyleSheet(f"""
            QTabBar {{
                background-color: {bg_medium};
                border-bottom: 1px solid {border};
            }}
            QTabBar::tab {{
                background-color: {bg_medium};
                color: {text_dim};
                border: none;
                border-bottom: 2px solid transparent;
                padding: 3px 8px;
                margin: 0;
            }}
            QTabBar::tab:selected {{
                color: {text};
                border-bottom: 2px solid {accent};
            }}
            QTabBar::tab:hover {{
                color: {text};
            }}
            QTabBar QPushButton {{
                background: transparent;
                color: {text_dim};
                border: none;
                border-radius: 8px;
                font-size: 12px;
                padding: 0;
            }}
            QTabBar QPushButton:hover {{
                background-color: {border};
                color: {text};
            }}
        """)

        # 分屏按钮：透明底，hover 时显示 accent —— 与关闭按钮风格一致
        split_btn_style = f"""
            QPushButton {{
                background-color: transparent;
                color: {text_dim};
                font-size: 15px;
                font-weight: bold;
            }}
            QPushButton:hover {{
                background-color: {accent};
                color: white;
            }}
        """
        self.split_h_btn.setStyleSheet(split_btn_style)
        self.split_v_btn.setStyleSheet(split_btn_style)

        # AI 补全开关：透明底；hover/选中（开启）时显示 accent
        toggle_btn_style = f"""
            QPushButton {{
                background-color: transparent;
                color: {text_dim};
                font-size: 16px;
                border-radius: 4px;
            }}
            QPushButton:hover {{
                background-color: {accent};
                color: white;
            }}
            QPushButton:checked {{
                background-color: {accent};
                color: white;
            }}
        """
        self.ai_btn.setStyleSheet(toggle_btn_style)
        # Markdown 预览开关与 AI 开关同款样式
        self.md_btn.setStyleSheet(toggle_btn_style)
        self.outline_btn.setStyleSheet(toggle_btn_style)
        self.live_btn.setStyleSheet(toggle_btn_style)
        self.follow_btn.setStyleSheet(toggle_btn_style)
        for button in self._nav_buttons:
            button.setStyleSheet(toggle_btn_style)
        self.read_btn.setStyleSheet(toggle_btn_style)
        self.more_btn.setStyleSheet(toggle_btn_style)
        self.outline.setStyleSheet(f"""
            QFrame {{ background: {bg_medium}; color: {text}; }}
            QTreeWidget {{ border: none; }}
            QTreeWidget::item {{ padding: 4px 1px; }}
            QTreeWidget::item:selected, QPushButton:checked {{
                background: {accent}; color: {readable_color(text, accent).name()};
            }}
            QLineEdit, QPushButton {{ border: 1px solid {border}; padding: 4px; color: {text}; }}
        """)
        self._edit_splitter.setStyleSheet(f"QSplitter::handle {{ background: {border}; }}")

        # 关闭按钮特殊样式
        self.close_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: transparent;
                color: {text_dim};
                font-size: 18px;
                font-weight: bold;
            }}
            QPushButton:hover {{
                background-color: #ef4444;
                color: white;
            }}
        """)

        # 编辑器样式
        editor_bg = self.theme.get('terminal_bg', '#282c34')
        editor_fg = self.theme.get('terminal_fg', '#abb2bf')

        # font-size 必须写在这里：它是编辑器自己的 QSS，优先级高于主窗口 GUI 字号的
        # app 级 `QWidget { font-size }`，从而保证编辑器字号跟随终端而非被 GUI 字号钉死。
        self.editor.setStyleSheet(f"""
            QPlainTextEdit {{
                background-color: {editor_bg};
                color: {editor_fg};
                border: none;
                padding: 4px 12px 4px 8px;
                font-size: {self._editor_point_size}pt;
                selection-background-color: {accent};
                selection-color: white;
            }}
        """)

        # Markdown 预览页：与编辑器同底色，用系统比例字体（阅读视图），
        # 字号跟随编辑器字号联动（标题等的相对缩放由 Qt 渲染时按默认字号换算）
        button_fg = readable_color(text_dim, code_background(self.theme)).name()
        self._format_bar.setStyleSheet(f"""
            QFrame {{ background: {editor_bg}; border: 1px solid {border}; border-radius: 5px; }}
            QPushButton {{ background: transparent; border: none; color: {editor_fg}; padding: 0; }}
            QPushButton:hover {{ background: {border}; }}
        """)
        self._md_browser.setStyleSheet(f"""
            QTextBrowser {{
                background-color: {editor_bg};
                color: {editor_fg};
                border: none;
                padding: 14px 22px;
                font-size: {self._editor_point_size + 1}pt;
                selection-background-color: {accent};
                selection-color: white;
            }}
            QPushButton {{
                color: {button_fg};
                background: transparent; border: none; padding: 0 6px;
                font-size: {min(12, max(9, self._editor_point_size - 1))}pt;
            }}
            QPushButton:hover {{ background: {border}; color: {text}; }}
        """)
        self._md_browser.rule_color = QColor(border)
        md_palette = self._md_browser.palette()
        md_palette.setColor(QPalette.ColorRole.Link, QColor(accent))
        self._md_browser.setPalette(md_palette)

        # AI 灰字建议用暗色文字 + 编辑器背景作底色（盖住下方真实文字），跟随主题
        self.editor.set_ai_ghost_color(QColor(self.theme.get('text_dim', '#6a737d')))
        self.editor.set_ai_ghost_bg(QColor(editor_bg))
        self.editor.set_ai_ghost_fg(QColor(editor_fg))

        # 行号条配色：默认用稍暗的 bg + 暗灰 fg，浅色主题则反向
        gutter_bg = self.theme.get('editor_gutter_bg')
        gutter_fg = self.theme.get('editor_gutter_fg')
        if not gutter_bg:
            gutter_bg = "#e8e8e8" if self.theme.get('is_light_theme') else "#21252b"
        if not gutter_fg:
            gutter_fg = "#888" if self.theme.get('is_light_theme') else "#5c6370"
        if isinstance(self.editor, CodeEditor):
            self.editor.set_line_number_colors(readable_color(gutter_fg, gutter_bg).name(), gutter_bg)
            current_line = self.theme.get('editor_current_line_bg')
            if not current_line:
                current_line = "#eaeaf2" if self.theme.get('is_light_theme') else "#2c313a"
            self.editor.set_current_line_color(current_line)

    def apply_theme(self, theme: dict):
        """应用新主题"""
        self.theme = theme
        self._apply_theme()
        self._md_code_highlighter.apply_theme(theme)
        if self._in_md_preview:
            self._render_md_preview()
        if isinstance(self._highlighter, SourceHighlighter):
            self._highlighter.apply_theme(theme)
        if hasattr(self, 'search_bar'):
            self.search_bar.apply_theme(theme)

    def apply_language(self):
        """语言切换时更新界面文本"""
        self.close_btn.setToolTip(t("editor.close_tooltip"))
        self.split_h_btn.setToolTip(t("editor.split_h_tooltip"))
        self.split_v_btn.setToolTip(t("editor.split_v_tooltip"))
        if hasattr(self, 'ai_btn'):
            self.ai_btn.setToolTip(t("editor.ai_toggle_tooltip"))
        self.live_btn.setToolTip(t('editor.live'))
        self.follow_btn.setToolTip(t('editor.follow'))
        self._sync_nav_buttons()
        self.more_btn.setToolTip(t('editor.more'))
        self.read_btn.setToolTip(t('editor.focus'))
        self.outline.apply_language()
        self.outline_btn.setToolTip(t('editor.outline'))
        self._md_browser.update_progress()
        self._md_browser.viewport().update()
        if self._in_md_preview and self._missing_images:
            self._render_md_preview()
        if hasattr(self, 'md_btn'):
            self.md_btn.setToolTip(t(
                "editor.html_preview_tooltip"
                if getattr(self, '_html_preview_supported', False)
                else "editor.md_preview_tooltip"))
        self._update_title()
        if hasattr(self, 'search_bar'):
            self.search_bar.apply_language()

    def set_ai_completion_enabled(self, enabled: bool):
        """设置本窗格 AI 补全开关，并同步标题栏按钮状态。"""
        enabled = bool(enabled)
        if hasattr(self, 'ai_btn') and self.ai_btn.isChecked() != enabled:
            self.ai_btn.blockSignals(True)
            self.ai_btn.setChecked(enabled)
            self.ai_btn.blockSignals(False)
        self.editor.set_ai_completion_enabled(enabled)

    def set_word_wrap(self, enabled: bool):
        """设置本窗格自动换行（下发到内部 CodeEditor）。"""
        self._global_wrap = bool(enabled)
        if self._md_preview_supported and self._md_wrap in ('on', 'off'):
            enabled = self._md_wrap == 'on'
        self.editor.set_word_wrap(bool(enabled))

    def _set_md_wrap(self, mode):
        if not app_config.update_config({'editor_markdown_word_wrap': mode}):
            QMessageBox.warning(self, t('editor.error'), t('editor.wrap_failed'))
            return
        for pane in QApplication.allWidgets():
            if isinstance(pane, FileEditorWidget) and pane._md_preview_supported:
                pane._md_wrap = mode
                pane.set_word_wrap(pane._global_wrap)

    def eventFilter(self, obj, event):
        """点击 / 聚焦本窗格的编辑区时，通知 EditorArea 把本窗格设为活动窗格。

        另负责 Cmd+/（注释切换）：在 ShortcutOverride 阶段把该键声明为
        「编辑器自行处理」，绕开主窗口全局 Ctrl+/（速查表）造成的歧义快捷键
        仲裁（歧义时两边都不触发）；随后按键以普通 KeyPress 落到编辑器，
        在这里直接调用 _toggle_comment。
        """
        if event.type() in (
            QEvent.Type.FocusIn,
            QEvent.Type.MouseButtonPress,
        ):
            self.pane_focused.emit()
        elif event.type() == QEvent.Type.ToolTip and obj is self._md_browser.viewport():
            href = self._md_browser.anchorAt(event.pos())
            hint = self._link_preview(QUrl(href)) if href else ''
            if hint:
                QToolTip.showText(event.globalPos(), html.escape(hint).replace('\n', '<br>'), obj)
                return True
        elif (obj is self.editor and self.editor._ime_composing
              and event.type() == QEvent.Type.ShortcutOverride):
            event.accept()
            return True
        elif obj is self.editor and event.type() in (QEvent.Type.FocusOut, QEvent.Type.Hide, QEvent.Type.Resize):
            self._format_bar.hide()
            self.editor._hide_links()
        elif (event.type() == QEvent.Type.Resize
                and getattr(self, '_md_browser', None) is not None
                and obj is self._md_browser.viewport()):
            # 预览视口变宽/变窄 → 防抖重渲染，让大图缩放跟上新视口宽
            if self._in_md_preview:
                self._md_refit_timer.start()
        elif obj is self.editor and event.type() in (
            QEvent.Type.ShortcutOverride,
            QEvent.Type.KeyPress,
        ):
            # macOS 上 Qt 把 Cmd 映射为 ControlModifier，故 Cmd+/ 即 Ctrl+/
            if (event.key() == Qt.Key.Key_Slash
                    and event.modifiers() == Qt.KeyboardModifier.ControlModifier):
                if event.type() == QEvent.Type.KeyPress:
                    self._toggle_comment()
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def set_active(self, active: bool, show_indicator: bool = True):
        """设置本窗格是否为活动窗格（仅多窗格分屏时显示高亮指示）。"""
        if active == self._is_active and show_indicator == self._show_active_indicator:
            return
        self._is_active = active
        self._show_active_indicator = show_indicator
        self._apply_theme()

    def _reading_key(self):
        if (not self._current_file or self._current_file in self._remote_locations
                or self._current_file in self._remote_sync_states):
            return None
        path = os.path.normcase(os.path.abspath(self._current_file))
        return hashlib.sha256(os.fsencode(path)).hexdigest()

    def _source_state(self):
        return [hashlib.sha256(self.editor.toPlainText().encode('utf-8')).hexdigest(),
                self.editor.textCursor().position(), self.editor.verticalScrollBar().value(),
                self.editor.horizontalScrollBar().value(),
                sorted(c.blockNumber() for c in self.editor._source_folds)[:2000]]

    def _restore_source_state(self, state):
        if (not isinstance(state, list) or len(state) != 5 or not isinstance(state[4], list)
                or not all(type(n) is int and 0 <= n < 2**30 for n in state[1:4] + state[4])
                or state[0] != hashlib.sha256(self.editor.toPlainText().encode('utf-8')).hexdigest()):
            return
        _, pos, vertical, horizontal, folds = state
        doc = self.editor.document()
        cursor = QTextCursor(doc)
        cursor.setPosition(min(pos, doc.characterCount() - 1))
        self.editor.setTextCursor(cursor)
        if folds:
            self.editor._source_folds = [QTextCursor(doc.findBlockByNumber(n))
                                         for n in folds[:2000] if n < doc.blockCount()]
            self.editor._refresh_folds()
        self.editor.verticalScrollBar().setValue(vertical)
        self.editor.horizontalScrollBar().setValue(horizontal)

    def _save_reading_position(self):
        key = self._reading_key()
        if not key or not self._md_preview_supported or self._loading:
            return
        source = self._source_state()
        location = list(self._md_location()[1:]) if self._in_md_preview and self._md_snapshot else None

        def store(cfg):
            changed = False
            for field, value in (('markdown_source_positions', source), ('markdown_positions', location)):
                history = cfg.get(field)
                if not isinstance(history, dict):
                    history = {}
                if value is not None and history.get(key) != value:
                    history.pop(key, None)
                    history[key] = value
                    cfg[field] = dict(list(history.items())[-100:])
                    changed = True
            return changed

        app_config.update_config_with(store)

    def _resume_reading(self):
        location = self._reading_resume
        self._reading_resume = None
        if not location:
            return False
        self._restore_md_location(location)
        return True

    def _save_view_state(self):
        """记录当前文件的视图位置（光标 + 滚动），切回时由 _restore_view_state 恢复。"""
        if not self._current_file or self._in_image_mode:
            return
        self._save_reading_position()
        key = os.path.abspath(self._current_file)
        # 重插到末尾实现近似 LRU；超限时淘汰最早的记录
        _VIEW_STATE_REGISTRY.pop(key, None)
        while len(_VIEW_STATE_REGISTRY) >= _VIEW_STATE_MAX:
            _VIEW_STATE_REGISTRY.pop(next(iter(_VIEW_STATE_REGISTRY)))
        _VIEW_STATE_REGISTRY[key] = {
            'cursor': self.editor.textCursor().position(),
            'scroll': self.editor.verticalScrollBar().value(),
            'md_scroll': (self._md_browser.verticalScrollBar().value()
                          if self._md_preview_supported else 0),
        }

    def _restore_view_state(self, file_path: str):
        """切回文件时恢复离开时的位置；无记录则停留在文件开头。

        光标位置对文档长度取 min 钳制（文件可能已被外部改短）；
        滚动条超范围时由 Qt 自行钳制。"""
        state = _VIEW_STATE_REGISTRY.get(os.path.abspath(file_path))
        if not state:
            # 无记录的新文件：预览页滚动清零，避免残留上一个文件的位置
            if self._in_md_preview:
                self._md_browser.verticalScrollBar().setValue(0)
            return
        doc = self.editor.document()
        cur = self.editor.textCursor()
        cur.setPosition(min(state['cursor'], max(0, doc.characterCount() - 1)))
        self.editor.setTextCursor(cur)
        vsb = self.editor.verticalScrollBar()
        vsb.setValue(state['scroll'])
        if vsb.value() != state['scroll']:
            # 自动换行等场景下布局未完成、范围还不够：下一轮事件循环补一次
            QTimer.singleShot(0, lambda v=state['scroll']: self._apply_scroll_later(file_path, v))
        if self._in_md_preview:
            self._md_browser.verticalScrollBar().setValue(state.get('md_scroll', 0))

    def _apply_scroll_later(self, path: str, value: int):
        """布局完成后的延迟滚动恢复；窗格可能已销毁，静默忽略。"""
        try:
            if self._current_file == path:
                self.editor.verticalScrollBar().setValue(value)
        except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
            pass

    def _switch_document(self, target=None):
        """Detach the outgoing document without destroying its undo stack."""
        self.editor.fold_source(collapse=False)
        self.editor._markdown_index = None
        self.editor._slug_key = self.editor._slug_choices = None
        old = self.editor.document()
        if self._external_change_timer:
            self._external_change_timer.stop()
        path = self._current_file
        if self._highlighter:
            self._highlighter.setDocument(None)
            self._highlighter.deleteLater()
            self._highlighter = None
        keep = path and not self._in_image_mode and path in self._tab_paths()
        old.setParent(self)
        if keep:
            dirty = self.is_modified()
            backed_up = self._autosave_tick()
            self._buffers[path] = _FileBuffer(
                old, self._original_content, self._file_encoding, self._file_eol,
                self._disk_content_hash, self._last_autosave_hash, dirty,
                self.editor.textCursor(), self.editor.verticalScrollBar().value(),
                backup_pending=dirty and not backed_up)
        if target is None:
            target = QTextDocument(self)
            target.setDocumentLayout(QPlainTextDocumentLayout(target))
        target.setDefaultFont(self.editor.font())
        self.editor.setDocument(target)
        if not keep:
            old.deleteLater()

    def _notify_file_too_large(self, size):
        message = t('editor.file_too_large_msg', size=f'{size / 1024 / 1024:.1f}').replace('\n', ' ')
        window = self.window()
        if isinstance(window, QMainWindow):
            window.statusBar().showMessage(message, 5000)
        else:
            QToolTip.showText(QCursor.pos(), message, self)

    def open_file(self, file_path: str) -> bool:
        """打开文件"""
        if file_path == self._current_file:
            return True
        buffer = self._buffers.get(file_path)
        missing = not os.path.isfile(file_path)
        if missing and not buffer:
            QMessageBox.warning(self, t("editor.error"), t("editor.file_not_found", path=file_path))
            return False

        # 切走前记住当前文件的视图位置（若后续校验失败留在原文件，也只是白记一笔）
        self._save_view_state()

        # 图片：走内联预览（QPixmap），跳过 "5MB 文本限制 / UTF-8 解码" 那条路径
        if buffer is None and Path(file_path).suffix.lower() in _IMAGE_EXTENSIONS:
            return self._open_image_file(file_path)

        # A dirty document owns its text even if the file changed or disappeared.
        if buffer and not buffer.dirty and not missing:
            try:
                unchanged = (os.path.getsize(file_path) <= _MAX_TEXT_FILE_BYTES
                             and file_sha256(file_path) == buffer.disk_hash)
            except OSError:
                unchanged = False
            if not unchanged:
                buffer = None
        if buffer is None:
            # 检查文件大小，太大的文件不打开
            try:
                file_size = os.path.getsize(file_path)
                if file_size > _MAX_TEXT_FILE_BYTES:
                    raise _EditorFileTooLargeError(file_size)
                raw = _read_editor_bytes(file_path)
            except _EditorFileTooLargeError as e:
                self._notify_file_too_large(e.size)
                return False
            except Exception as e:
                QMessageBox.warning(self, t("editor.error"), t("editor.read_error", error=e))
                return False
            if _looks_binary(raw):
                QMessageBox.warning(self, t("editor.binary_title"),
                                  t("editor.binary_msg"))
                return False
            content, encoding = _decode_with_fallback(raw)
        # 切到文本编辑器视图（可能此前在显示图片）
        self._image_pixmap = None
        self._stack.setCurrentIndex(0)
        # 上一个文件的预览态必须在填充新内容之前清掉：否则下面 setPlainText
        # 触发的 _on_text_changed 会看到旧的 _in_md_preview=True，把新文件
        # （哪怕是 1.6MB 的 .py）按 markdown 白渲染一遍；超阈值的 .md 走
        # "默认源码视图"分支时更是没人重置它，源码视图里每敲一键都在重渲染
        # 隐藏的预览页。装载完再由下面的 _set_md_preview 决定是否进预览。
        self._reset_md_preview_state()

        # 加载文件内容。
        # 关键：整段置于 _loading 保护下。此前 _current_file / _original_content
        # 已指向新文件、而 editor 还留着旧内容（新窗格则为空）时，中间的
        # _maybe_restore_autosave 会弹模态对话框 —— 对话框带来的焦点变化触发
        # 失焦自动保存，看到「基准=新文件内容，缓冲区=空」判定为已修改，
        # 直接把空内容写进刚打开的文件，造成数据丢失（实测可复现）。
        self._loading = True
        try:
            self._switch_document(buffer.document if buffer else None)
            self._in_image_mode = False
            previous = self._buffers.pop(file_path, None)
            if previous and previous is not buffer:
                previous.document.deleteLater()
            self._current_file = file_path
            if buffer:
                self._original_content = buffer.original
                self._file_encoding = buffer.encoding
                self._file_eol = buffer.eol
                self._file_missing = missing
                self._disk_content_hash = buffer.disk_hash
                self._disk_content_path = file_path
                self._last_autosave_hash = buffer.backup_hash
                self._last_saved_hash = None
                self._setup_highlighter(file_path)
                self._mark_baseline(dirty=buffer.dirty)
            else:
                self._file_encoding = encoding
                self._file_eol = _detect_eol(raw)
                self._file_missing = False
                self._original_content = content  # 保存原始内容用于比较
                self._disk_content_hash = hashlib.sha256(raw).hexdigest()
                self._disk_content_path = file_path
                self._last_saved_hash = None
                # 先挂高亮器再填内容：否则旧高亮器先扫一遍、新高亮器再全量重扫
                self._setup_highlighter(file_path)
                # 崩溃恢复：存在更新的自动保存备份 → 询问是否恢复（恢复后为「已修改」态）
                restored = self._maybe_restore_autosave(file_path, content)
                if restored is not None:
                    self.editor.setPlainText(restored)
                    self._last_autosave_hash = hashlib.sha1(
                        restored.encode('utf-8')).hexdigest()
                    self._mark_baseline(dirty=True)
                else:
                    self.editor.setPlainText(content)
                    self._last_autosave_hash = None
                    self._mark_baseline()
        finally:
            self._loading = False
        # 启动周期性自动保存（崩溃恢复）
        self._autosave_timer.start()

        # 切换文件时关闭已打开的查找栏（旧文件的高亮已无意义）
        if hasattr(self, 'search_bar') and not self.search_bar.isHidden():
            self.search_bar.close_search()

        # Markdown 文件打开默认停在源码视图（用户要求：点开就能直接编辑），
        # 点 ◎ / 快捷键才进渲染预览；上面的 _reset_md_preview_state 已保证
        # 从预览态切换文件时也回到源码视图，不继承上一个文件的预览态。
        # 开了「Markdown 默认预览」设置（MD_DEFAULT_PREVIEW）则恢复老行为：
        # 小于阈值的 .md 打开即进预览，超大文件仍先开源码视图（渲染秒级会卡）。
        # HTML 文件复用同一个 ◎ 按钮，但走系统浏览器预览（Qt 富文本渲染不了
        # 真实网页的 CSS/JS，内嵌 WebEngine 又太重）
        suffix = Path(file_path).suffix.lower()
        is_md = suffix in ('.md', '.markdown')
        self._set_md_support(is_md)
        self._set_html_support(suffix in ('.html', '.htm'))
        if is_md and self.MD_DEFAULT_PREVIEW:
            size = len(raw) if buffer is None else len(buffer.document.toPlainText().encode('utf-8'))
            if size <= _MD_AUTO_PREVIEW_MAX_BYTES:
                self._set_md_preview(True, sync_scroll=False)

        # 恢复上次离开该文件时的视图位置（光标 + 滚动）
        self._restore_view_state(file_path)
        if buffer:
            self.editor.setTextCursor(buffer.cursor)
            self.editor.verticalScrollBar().setValue(buffer.scroll)

        if is_md:
            self._restore_source_state(self._source_resume)
        if self._in_md_preview:
            self._resume_reading()
        # 更新标题
        self._update_title()

        # 开始监听外部变更
        self._start_watching(file_path)

        if file_path in self._remote_sync_states:
            self.remote_file_loaded.emit(file_path, self._disk_content_hash)

        # 登记/选中本文件的窗格内标签
        self._sync_tab_for_current_file()

        return True

    # ---------- 窗格内文件标签 ----------

    def _tab_paths(self) -> list:
        """当前标签条上的文件路径列表（tabData 为唯一事实来源）。"""
        return [self.tab_bar.tabData(i) for i in range(self.tab_bar.count())]

    def _refresh_tab_strip_visibility(self):
        self.tab_bar.setVisible(self.tab_bar.count() >= 2 or self._preview_path is not None)

    def _sync_tab_for_current_file(self):
        """open_file 成功后登记/选中当前文件的标签（幂等，重复打开不加重）。"""
        path = self._current_file
        if not path:
            return
        idx = self.add_background_file_tab(path)
        self._tab_guard = True
        try:
            self.tab_bar.setCurrentIndex(idx)
        finally:
            self._tab_guard = False

    def add_background_file_tab(self, path):
        """Register a file without replacing the current document or moving focus."""
        paths = self._tab_paths()
        if path in paths:
            return paths.index(path)
        self._tab_guard = True
        try:
            idx = self.tab_bar.addTab(os.path.basename(path))
            self.tab_bar.setTabData(idx, path)
            self.tab_bar.install_close_button(idx)
            self.tab_bar.setTabToolTip(idx, path)
        finally:
            self._tab_guard = False
        self._refresh_tab_strip_visibility()
        return idx

    def _pin_preview_tab(self, index):
        if index >= 0 and self._preview_path and self.tab_bar.tabData(index) == self._preview_path:
            self._preview_path = None
            self._refresh_file_tab(index)
            self._refresh_tab_strip_visibility()

    def _refresh_file_tab(self, index):
        path = self.tab_bar.tabData(index)
        if not path:
            return
        buffer = self._buffers.get(path)
        dirty = self.is_modified() if path == self._current_file else buffer and buffer.dirty
        mark = '● ' if dirty else '◇ ' if path == self._preview_path else ''
        title = mark + os.path.basename(path)
        if title != self.tab_bar.tabText(index):
            self.tab_bar.setTabText(index, title)

    def open_from_explorer(self, path, preview=False):
        existing = path in self._tab_paths()
        previous = self._preview_path
        if not self.open_file(path):
            return False
        if preview and not existing and not self.is_modified():
            if previous and previous in self._tab_paths():
                buffer = self._buffers.get(previous)
                if not buffer or not buffer.dirty:
                    self._remove_tab_by_path(previous)
            self._preview_path = path
        elif not preview and path == previous:
            self._preview_path = None
        self._refresh_file_tab(self.tab_bar.currentIndex())
        self._refresh_tab_strip_visibility()
        return True

    def _remove_tab_by_path(self, path: str):
        buffer = self._buffers.pop(path, None)
        if buffer:
            buffer.document.deleteLater()
        if path == self._preview_path:
            self._preview_path = None
        paths = self._tab_paths()
        if path in paths:
            self._tab_guard = True
            try:
                self.tab_bar.removeTab(paths.index(path))
            finally:
                self._tab_guard = False
            self._refresh_tab_strip_visibility()
            self._release_remote_tab(path)

    def _release_remote_tab(self, path):
        self._remote_locations.pop(path, None)
        self._remote_sync_states.pop(path, None)
        self.remote_file_closed.emit(path)

    def _on_file_tab_changed(self, idx: int):
        """用户点了另一个文件标签 → 经 open_file 装载（含脏缓冲提示等全套机制）。"""
        if self._tab_guard or idx < 0:
            return
        path = self.tab_bar.tabData(idx)
        if not path or path == self._current_file:
            return
        if not self.open_file(path):
            # 打开失败 / 用户取消 → 选回原文件的标签；文件已消失则顺手摘掉死标签
            self._tab_guard = True
            try:
                paths = self._tab_paths()
                if self._current_file in paths:
                    self.tab_bar.setCurrentIndex(paths.index(self._current_file))
            finally:
                self._tab_guard = False
            if path and not os.path.isfile(path):
                self._remove_tab_by_path(path)

    def _on_file_tab_close_requested(self, idx: int):
        path = self.tab_bar.tabData(idx)
        if path == self._current_file:
            # 关当前文件：与 × 按钮/Cmd+W 同路径（含未保存提示、切到邻座）
            self._close_editor()
            return
        if path:
            buffer = self._buffers.get(path)
            if buffer and buffer.dirty:
                active = self._current_file
                if self.open_file(path):
                    self._close_editor(prefer_path=active)
            else:
                self._remove_tab_by_path(path)

    def _close_tab_paths(self, paths: list):
        """按路径批量关闭标签（右键菜单的关闭其他/左侧/右侧走这里）。

        当前文件放最后关：它可能有未保存改动要弹提示，而且关掉它会连带
        切换/收起窗格 —— 先把其它标签摘干净，语义最直观。
        """
        current = self._current_file
        for path in [p for p in paths if p and p != current]:
            self._on_file_tab_close_requested(self._tab_paths().index(path))
            if path in self._tab_paths():
                return
        if current and current in paths and self.open_file(current):
            self._close_editor()

    def _reset_md_preview_state(self):
        """退出预览态的静默版：只清标志与按钮勾选，不切页、不动焦点、不渲染。

        open_file 在装载新内容前调用（见那里的注释）；与 _set_md_preview(False)
        的区别是后者会 editor.setFocus()——装载中间态不应挂任何焦点变化。
        """
        if self._focus_dialog:
            self._previous_mode = 'preview'
            self._focus_dialog.reject()
        self._outline_refresh.stop()
        self.outline.hide()
        self.outline.query.clear()
        self.outline.populate([])
        self._fold_cursors.clear()
        self._md_browser.folded_lines.clear()
        self._md_browser.collapsed.clear()
        self._md_browser.hidden_tables.clear()
        self._reading_resume = None
        self._leave_split()
        self.search_bar.set_target(self.editor)
        self._in_md_preview = False
        if self.md_btn.isChecked():
            self.md_btn.blockSignals(True)
            self.md_btn.setChecked(False)
            self.md_btn.blockSignals(False)

    def _set_md_support(self, supported: bool):
        """标记当前文件是否支持 Markdown 预览，并同步按钮可见性。"""
        supported = bool(supported)
        self._md_preview_supported = supported
        if not self._current_file:
            self._md_back.clear()
            self._md_forward.clear()
        self._sync_nav_buttons()
        if supported:
            cfg = app_config.read_config()
            mode = cfg.get('editor_markdown_word_wrap')
            sources = cfg.get('markdown_source_positions')
            self._source_resume = sources.get(self._reading_key()) if isinstance(sources, dict) else None
            positions = cfg.get('markdown_positions')
            saved = positions.get(self._reading_key()) if isinstance(positions, dict) else None
            if (isinstance(saved, list) and len(saved) == 8
                    and all(type(n) is int and abs(n) < 2**30 for n in saved[:6])
                    and all(isinstance(h, str) for h in saved[6:])):
                self._reading_resume = (self._current_file, *saved)
            style = cfg.get('markdown_reading_style', {})
            for key, values in self._style_choices.items():
                if isinstance(style, dict) and style.get(key) in values:
                    self._reading_style[key] = style[key]
            self._md_wrap = mode if mode in ('on', 'off') else 'inherit'
        self.set_word_wrap(self._global_wrap)
        self._compact_header()
        self.live_btn.setVisible(supported)
        self.outline_btn.setVisible(supported)
        if supported and self.outline.pin.isChecked():
            self.outline.show()
            self._populate_outline()
        self.md_btn.setVisible(supported)
        if not supported:
            self._reset_md_preview_state()
            self._md_tables.clear()
            self._md_browser.hidden_tables.clear()
            self._md_browser.clear()
            self._image_rows.clear()
            self._md_img_cache.clear()

    def _set_html_support(self, supported: bool):
        """标记当前文件是否为 HTML（预览走系统浏览器），并调整 ◎ 按钮语义。

        HTML 模式下按钮不是开关（浏览器打开是一次性动作），置为不可勾选；
        与 _set_md_support 共用同一个按钮，二者互斥（一个文件不会既是 md
        又是 html），谁为真谁接管按钮的可见性/提示语。
        """
        supported = bool(supported)
        self._html_preview_supported = supported
        if supported:
            self.md_btn.setVisible(True)
            self.md_btn.setCheckable(False)
            self.md_btn.setToolTip(t("editor.html_preview_tooltip"))
        else:
            # 交还给 markdown 语义（可见性已由 _set_md_support 决定）
            self.md_btn.setCheckable(True)
            self.md_btn.setToolTip(t("editor.md_preview_tooltip"))

    def _on_preview_btn_clicked(self, checked: bool):
        """◎ 按钮点击分发：HTML → 系统浏览器；Markdown → 内置渲染预览。"""
        if getattr(self, '_html_preview_supported', False):
            self._open_html_preview()
        else:
            self._set_md_preview(checked)

    def _open_html_preview(self):
        """把当前 HTML 文件交给系统默认浏览器预览。

        有未保存修改时先落盘——预览的意义就是看当前内容；不落盘的话
        浏览器打开的是旧版本，更迷惑。save_file 失败（只读/冲突弹窗被
        取消等）则不打开，避免看着旧内容误以为是新改动。
        """
        if not self._current_file:
            return
        if self.is_modified() and not self.save_file():
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(self._current_file))

    def _toggle_md_preview(self):
        """快捷键入口：markdown 文件上切换 源码/预览；HTML 文件打开浏览器
        预览；其他文件无操作。"""
        if getattr(self, '_html_preview_supported', False) and not self._in_image_mode:
            self._open_html_preview()
        elif self._md_preview_supported and not self._in_image_mode:
            self._set_md_preview(self._md_split or not self._in_md_preview)

    def _remember_md_ratio(self):
        sizes = self._edit_splitter.sizes()
        if len(sizes) == 2 and min(sizes) > 0:
            self._md_ratio = sizes[0] / sum(sizes)
            self._md_save_ratio.start(350)

    def _save_md_ratio(self):
        self._md_save_ratio.stop()
        app_config.update_config({'markdown_split_ratio': self._md_ratio})

    def _queue_follow(self):
        self._md_follow_pending = False
        if self._md_split and self.follow_btn.isChecked() and not self._loading:
            if not self._md_follow.isActive():
                self._md_follow.start(16)

    def _line_map(self):
        if self._md_lines is None:
            self._md_lines = preview_lines(self._md_browser.document(), self._md_snapshot)
        return self._md_lines

    def _follow_source(self):
        if not self._md_split or not self.follow_btn.isChecked() or self._loading:
            return
        if self._md_live.isActive():
            self._md_follow_pending = True
            return
        source = self.editor.verticalScrollBar()
        view = self._md_browser
        bar = view.verticalScrollBar()
        if bar.isSliderDown() or not self._md_snapshot:
            return
        if source.value() == 0:
            bar.setValue(0)
        elif source.value() == source.maximum():
            bar.setValue(bar.maximum())
        else:
            first = self.editor.firstVisibleBlock()
            line = first.blockNumber()
            mapping = self._line_map()
            index = min(len(mapping) - 1, bisect_left(mapping, line))
            if index and mapping[index] > line:
                index -= 1
            block = view.document().findBlockByNumber(index)
            while block.isValid() and not block.isVisible():
                block = block.previous()
            if block.isValid():
                top = view.cursorRect(QTextCursor(block)).top()
                # A wrapped source paragraph can cover many screenfuls.
                if first.lineCount() > 1 and mapping[index] == line:
                    hidden = max(0, -self.editor.cursorRect(QTextCursor(first)).top())
                    fraction = min(1, hidden / max(1, self.editor.blockBoundingRect(first).height()))
                    top += round(fraction * view.document().documentLayout().blockBoundingRect(block).height())
                bar.setValue(bar.value() + top - 4)

    def _leave_split(self, *, keep_preview=False):
        self._md_live.stop()
        self._md_refit_timer.stop()
        self._md_follow.stop()
        self._md_follow_pending = False
        self.follow_btn.hide()
        if not keep_preview:
            self._md_snapshot = []
            self._md_lines = None
        if self._md_save_ratio.isActive():
            self._save_md_ratio()
        self._md_adjust.stop()
        if self._md_split:
            self.disconnect(self._md_edit_connection)
            self._md_pending_edits.clear()
            sizes = self._edit_splitter.sizes()
            if len(sizes) == 2 and min(sizes) > 0:
                self._md_ratio = sizes[0] / sum(sizes)
            self._md_split = False
            self.live_btn.setChecked(False)
            self._preview_layout.addWidget(self._md_browser)
            self._md_browser.show()

    def _set_live_preview(self, enabled):
        if not enabled or not self._md_preview_supported:
            self._set_md_preview(False, sync_scroll=False)
            return
        if self._md_split:
            return
        if not self.search_bar.isHidden():
            self.search_bar.close_search()
        was_preview = self._in_md_preview
        self._md_split = self._in_md_preview = True
        self._md_edit_connection = self.editor.document().contentsChange.connect(self._record_md_edit)
        self.live_btn.setChecked(True)
        self.md_btn.setChecked(False)
        self._stack.setCurrentIndex(0)
        self._edit_splitter.addWidget(self._md_browser)
        self._md_browser.show()
        self.follow_btn.show()
        if self._md_ratio is None:
            ratio = app_config.read_config().get('markdown_split_ratio')
            self._md_ratio = ratio if isinstance(ratio, (float, int)) and 0 < ratio < 1 else .5
        width = max(1, self._edit_splitter.width() - self._edit_splitter.handleWidth())
        left = round(width * self._md_ratio)
        self._edit_splitter.setSizes([left, width - left])
        if not was_preview or not self._md_snapshot:
            self._render_md_preview()
        else:
            self._md_refit_timer.start()
        restored = not was_preview and self._resume_reading()
        if not restored and self.follow_btn.isChecked():
            if was_preview:
                self._sync_md_scroll(to_preview=False)
            else:
                self._queue_follow()
        self.editor.setFocus()

    def _record_md_edit(self, position, removed, added):
        # The preview can still be clicked between several edits and the next
        # render. Track positions in Qt units, even for repeated lines and emoji.
        if not self._loading:
            self._md_pending_edits.append((position, removed, added))

    def _source_line_now(self, line, *, require_original=False):
        if not self._md_pending_edits:
            return line
        offset = utf16_length('\n'.join(self._md_snapshot[:line])) + int(line > 0)
        for start, removed, added in self._md_pending_edits:
            if offset >= start + removed:
                offset += added - removed
            elif offset >= start:
                if require_original:
                    return None  # The old line may have been replaced by an identical sibling.
                offset = start
        doc = self.editor.document()
        return doc.findBlock(min(offset, doc.characterCount() - 1)).blockNumber()

    def _refresh_live_preview(self):
        if not self._md_split or self._loading:
            return
        lines = self.editor.toPlainText().split('\n')
        if (self._md_snapshot and len(lines) == len(self._md_snapshot)
                and patch_line(self._md_browser.document(), self._md_snapshot,
                               lines, self._line_map(), self._mixed_spacing(self._md_browser.document()))):
            self._md_snapshot = lines
            self._md_pending_edits.clear()
            self._md_last_full_edit = False
            self._md_browser.update_progress()
            self._queue_visible_images()
            if not self.outline.isHidden():
                self._outline_refresh.start(80)
        else:
            self._render_md_preview()
            self._md_last_full_edit = True
        # Only a source scroll should interrupt independent reading.
        if self._md_follow_pending:
            self._queue_follow()

    def _preview_undo(self, redo):
        if not self.editor.isReadOnly():
            (self.editor.redo if redo else self.editor.undo)()
            if self._md_live.isActive():
                self._md_live.stop()
                self._refresh_live_preview()

    def _remember_fold(self, number, folded):
        if folded:
            line = self._source_line_now(number)
            block = self.editor.document().findBlockByNumber(line)
            if block.isValid():
                self._fold_cursors[number] = QTextCursor(block)
        else:
            self._fold_cursors.pop(number, None)

    def _index_tasks(self):
        # A task marker is structural. Paragraph text (including emoji and
        # repeated labels) is never a reliable key for a write operation.
        self._tasks = {}
        rendered = self._md_browser.tasks
        if not rendered:
            return
        lines = [n for n, text in markdown_source.prose(self._md_snapshot)
                 if markdown_source.TASK.match(text)]
        if len(lines) != len(rendered) or any(self._md_snapshot[n].startswith(('    ', '\t')) for n in lines):
            lines = markdown_editing.task_lines(self._md_snapshot)
        if len(lines) == len(rendered):
            self._tasks = dict(zip(rendered, lines))

    def _next_pending_task(self):
        if self._md_live.isActive():
            self._refresh_live_preview()
        view = self._md_browser
        if not view.pending_tasks:
            return
        i = view.pending_index % len(view.pending_tasks)
        self._jump_heading(view.pending_tasks[i])
        view.pending_index = i + 1

    def _toggle_md_task(self, number):
        if self.editor.isReadOnly() or not self._md_snapshot:
            return
        original = self._tasks.get(number)
        if original is None:
            self._locate_source(number)
            return
        line = self._source_line_now(original, require_original=True)
        if line is None:
            self._render_md_preview()
            return
        block = self.editor.document().findBlockByNumber(line)
        match = markdown_source.TASK.match(block.text())
        if not match or block.previous().userState() > 0 or block.text() != self._md_snapshot[original]:
            self._render_md_preview()
            return
        cursor = QTextCursor(block)
        cursor.setPosition(block.position() + match.start(1))
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText('x' if match[1] == ' ' else ' ')
        if self._md_live.isActive():
            self._md_live.stop()
            self._refresh_live_preview()

    def _copy_md_code(self, first):
        view = self._md_browser
        block = view.document().findBlockByNumber(first)
        header = block.previous().blockFormat()
        if header.stringProperty(PAD) != 'top':
            return
        if header.hasProperty(FENCE_LINE):
            line = self._source_line_now(header.intProperty(FENCE_LINE))
            lines = self.editor.toPlainText().split('\n') if self._md_live.isActive() else self._md_snapshot
            section = next((body for start, _, body in fenced_sections(lines) if start == line), None)
            if section is None:
                self._render_md_preview()
                return
        else:
            # Indented code has no explicit delimiters. Avoid copying old text
            # when an edit could have moved or removed this block.
            if self._md_live.isActive():
                self._render_md_preview()
                return
            section = []
            while block.isValid() and not block.blockFormat().hasProperty(PAD):
                section.append(block.text().removeprefix('  '))
                block = block.next()
        QApplication.clipboard().setText('\n'.join(section))
        view.copied(first)

    def _locate_source(self, block):
        if not self._in_md_preview or not self._md_snapshot:
            return
        self._md_adjust.stop()
        mapping = self._line_map()
        if 0 <= block < len(mapping):
            line = self._source_line_now(self._tasks.get(block, mapping[block]))
            if self._focus_dialog:
                self._focus_dialog.reject()
            self.goto_line(line + 1)

    def _show_outline(self):
        if not self.outline.isHidden():
            self.outline.pin.setChecked(False)
            self.outline.hide()
            (self._md_browser if self._in_md_preview else self.editor).setFocus()
            return
        if self._md_live.isActive():
            self._render_md_preview()
        width = (self._focus_dialog or self).width()
        self.outline.setFixedWidth(max(155, min(245, width // 4)))
        self.outline.show()
        self._populate_outline()
        self.outline.query.setFocus()
        self.outline.query.selectAll()

    def _section_menu(self, pos):
        tree = self.outline.tree
        item = tree.itemAt(pos)
        if not item:
            return
        position = item.data(0, Qt.ItemDataRole.UserRole)
        menu = QMenu(tree)
        if self._in_md_preview:
            menu.addAction(t('editor.fold_section'), lambda: self._md_browser.toggle_section(position))
            menu.addAction(t('editor.fold_all'), lambda: self._md_browser.fold_sections(True))
            menu.addAction(t('editor.unfold_all'), lambda: self._md_browser.fold_sections(False))
        else:
            self._source_fold_actions(menu, position)
        if not self.editor.isReadOnly():
            source = self.editor.toPlainText().split('\n')
            headings = list(source_headings(source))
            if not self._in_md_preview and headings != self.outline.entries:
                self._populate_outline()
                return
            if self._in_md_preview:
                if (self._md_live.isActive() or len(headings) != len(self._md_browser.headings)
                        or position not in self._md_browser.headings):
                    self._render_md_preview()
                    return
                line = headings[self._md_browser.headings.index(position)][0]
            else:
                line = position
            revision = self.editor.document().revision()
            for direction, key in [(-1, 'dirhistory.move_up'), (1, 'dirhistory.move_down')]:
                change = markdown_source.swap_sections(source, headings, line, direction)
                action = menu.addAction(t(key))
                action.setEnabled(change is not None)
                action.triggered.connect(lambda checked, edit=change: self._move_section(edit, revision))
        menu.exec(tree.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _drag_section(self, start, target, after):
        if self.editor.isReadOnly() or self.outline.query.text():
            return
        source = self.editor.toPlainText().split('\n')
        headings = list(source_headings(source))
        positions = self.outline.positions
        if (self._md_live.isActive() or start not in positions or target not in positions
                or [h[1] for h in headings] != [h[1] for h in self.outline.entries]
                or (self._in_md_preview and self._md_snapshot != source)
                or (not self._in_md_preview and self.outline.entries != headings)):
            self._populate_outline()
            return
        change = markdown_source.reorder_section(source, headings, positions.index(start),
                                                 positions.index(target), after)
        self._move_section(change, self.editor.document().revision())

    def _move_section(self, change, revision):
        if not change or revision != self.editor.document().revision() or self.editor.isReadOnly():
            return
        start, end, replacement, destination = change
        markdown_editing.replace_lines(self.editor, start, end, replacement, destination)
        if self._md_live.isActive():
            self._md_live.stop()
            self._refresh_live_preview()
        self._populate_outline()
        if self._in_md_preview:
            entries = list(source_headings(self._md_snapshot))
            index = next((i for i, item in enumerate(entries) if item[0] == destination), None)
            if index is not None and index < len(self._md_browser.headings):
                self._jump_heading(self._md_browser.headings[index])
        else:
            self.editor.ensureCursorVisible()

    def _populate_outline(self):
        if self.outline.isHidden():
            return
        if self._in_md_preview:
            entries = []
            block = self._md_browser.document().begin()
            while block.isValid():
                level = block.blockFormat().headingLevel()
                if level:
                    entries.append((block.blockNumber(), level, block.text()))
                block = block.next()
        else:
            entries = list(source_headings(self.editor.toPlainText().split('\n')))
        self.outline.populate(entries)
        self._mark_heading()

    def _mark_heading(self):
        if self.outline.isHidden():
            return
        if self._in_md_preview:
            view = self._md_browser
            position = view.cursorForPosition(QPoint(6, 18)).blockNumber()
        else:
            position = self.editor.firstVisibleBlock().blockNumber()
            if self.sender() is self.editor:
                position = self.editor.textCursor().blockNumber()
        self.outline.mark(position)

    def _jump_heading(self, position):
        if not self.outline.pin.isChecked():
            self.outline.hide()
        if not self._in_md_preview:
            self.goto_line(position + 1)
            return
        view = self._md_browser
        block = view.document().findBlockByNumber(position)
        if not block.isValid():
            return
        if self._md_split:
            self._locate_source(position)
            self._md_follow.stop()
        cursor = QTextCursor(block)
        view.reveal_match(cursor)
        view.setTextCursor(cursor)
        scroll = view.verticalScrollBar()
        scroll.setValue(scroll.value() + view.cursorRect(cursor).top() - 8)
        if not self._md_split:
            view.setFocus()
        self.outline.mark(position)

    _style_choices = {'width': (680, 820, 940, 1120), 'lines': (130, 145, 158, 180, 200),
                      'spacing': (0, 30, 60, 90, 120)}

    def _style_menu(self, parent):
        menu = QMenu(parent)
        for key, options in self._style_choices.items():
            submenu = menu.addMenu(t('editor.read_' + key))
            group = QActionGroup(submenu)
            for value in options:
                action = submenu.addAction(str(value) + (' px' if key == 'width' else '%'))
                group.addAction(action)
                action.setCheckable(True)
                action.setChecked(self._reading_style[key] == value)
                action.triggered.connect(lambda checked, k=key, v=value: self._set_reading_style(k, v))
        return menu

    def _set_reading_style(self, key, value):
        self._reading_style[key] = value
        app_config.update_config({'markdown_reading_style': dict(self._reading_style)})
        location = self._md_location()
        self._md_browser.setMaximumWidth(self._reading_style['width'])
        self._render_md_preview()
        self._restore_md_location(location)

    def _focus_reading(self):
        """Temporarily host the same preview and search in a centred reader."""
        if self._focus_dialog or not self._md_preview_supported:
            return
        self._previous_mode = 'preview' if self._in_md_preview else 'source'
        if self._md_split:
            self._previous_mode = 'split'
        self._previous_scroll = self.editor.verticalScrollBar().value()
        if not self._in_md_preview or self._md_split:
            self._set_md_preview(True)
        dialog = self._focus_dialog = QDialog(self)
        dialog.setWindowTitle(os.path.basename(self._current_file) + ' · ' + t('editor.focus'))
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        bg = self.theme.get('terminal_bg', '#282c34')
        fg = self.theme.get('terminal_fg', '#abb2bf')
        dialog.setStyleSheet(f'QDialog {{ background: {bg}; }} QPushButton {{ color: {fg}; background: {bg}; padding: 6px; }}')
        layout = QVBoxLayout(dialog)
        toolbar = QHBoxLayout()
        self._focus_nav = self._make_nav_buttons(toolbar)
        self._sync_nav_buttons()
        for label, action in ((t('editor.outline'), self._show_outline),
                              (t('editor.search_placeholder'), self._open_search),
                              (t('common.close') + '  Esc', dialog.reject)):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(action)
            toolbar.addWidget(button)
        style_button = QPushButton('Aa')
        style_button.setToolTip(t('editor.typography'))
        style_button.setMenu(self._style_menu(style_button))
        toolbar.insertWidget(4, style_button)
        toolbar.insertStretch(5)
        layout.addLayout(toolbar)
        searching = not self.search_bar.isHidden()
        layout.addWidget(self.search_bar)
        self.search_bar.setVisible(searching)
        row = QHBoxLayout()
        show_tree = not self.outline.isHidden()
        row.addWidget(self.outline)
        self.outline.setVisible(show_tree)
        row.addStretch(1)
        self._md_browser.setMaximumWidth(self._reading_style['width'])
        row.addWidget(self._md_browser, 100)
        row.addStretch(1)
        layout.addLayout(row, 1)
        self._md_browser.show()
        for key, slot in ((QKeySequence.StandardKey.Find, self._open_search),
                          (QKeySequence.StandardKey.FindNext, self._find_next_or_open),
                          (QKeySequence.StandardKey.FindPrevious, self._find_prev_or_open)):
            sc = QShortcut(QKeySequence(key), dialog)
            sc.activated.connect(slot)
        dialog.finished.connect(self._restore_reading)
        dialog.showMaximized()
        if self._reading_style['lines'] != 158 or self._reading_style['spacing'] != 60:
            self._render_md_preview()
        self._md_browser.setFocus()

    def _restore_reading(self):
        dialog = self._focus_dialog
        self._focus_dialog = None
        if not self.search_bar.isHidden():
            self.search_bar.close_search()
        self.layout().insertWidget(self.layout().count() - 1, self.search_bar)
        self.search_bar.hide()
        shown = not self.outline.isHidden()
        self._reading_row.insertWidget(0, self.outline)
        self.outline.setVisible(shown)
        self._md_browser.setMaximumWidth(16777215)
        self._preview_layout.addWidget(self._md_browser)
        self._md_browser.show()
        dialog.deleteLater()
        if self._previous_mode != 'source' and (self._reading_style['lines'] != 158 or self._reading_style['spacing'] != 60):
            self._render_md_preview()
        if self._previous_mode == 'split':
            self._set_live_preview(True)
            self._md_adjust.stop()
        elif self._previous_mode == 'source':
            self._set_md_preview(False, sync_scroll=False)
        if self._previous_mode != 'preview':
            self.editor.verticalScrollBar().setValue(self._previous_scroll)
        else:
            self._md_browser.setFocus()

    def _set_md_preview(self, on: bool, sync_scroll: bool = True):
        """切换 源码编辑 / 渲染预览。预览为只读，不触碰编辑器缓冲区。

        sync_scroll: 是否按滚动比例同步阅读位置。用户手动切换时要同步；
        open_file 的程序性切换传 False——那时源码还在顶部，同步的延迟校正
        会把 _restore_view_state 刚恢复的预览位置踩回去。
        """
        on = bool(on) and self._md_preview_supported
        if not on and self._in_md_preview:
            self._save_reading_position()
        reuse = on and self._in_md_preview and bool(self._md_snapshot)
        if reuse and self._md_live.isActive():
            self._refresh_live_preview()
        self._leave_split(keep_preview=reuse)
        if self.md_btn.isChecked() != on:
            self.md_btn.blockSignals(True)
            self.md_btn.setChecked(on)
            self.md_btn.blockSignals(False)
        was = self._in_md_preview
        self._in_md_preview = on
        if on:
            # 关闭旧视图的查找栏，下次查找按当前焦点绑定目标文档。
            if hasattr(self, 'search_bar') and not self.search_bar.isHidden():
                self.search_bar.close_search()
            self._stack.setCurrentIndex(2)
            if reuse:
                self._md_refit_timer.start()
            else:
                self._render_md_preview()
            if not was and sync_scroll and not self._resume_reading():
                self._sync_md_scroll(to_preview=True)
        elif not self._in_image_mode:
            if was and not self.search_bar.isHidden():
                self.search_bar.close_search()
            self.search_bar.set_target(self.editor)
            self._stack.setCurrentIndex(0)
            if was and sync_scroll:
                self._sync_md_scroll(to_preview=False)
            self.editor.setFocus()
            self._populate_outline()

    def _sync_md_scroll(self, to_preview: bool):
        """源码↔预览互切时按滚动比例近似同步阅读位置。

        两边文档结构不同（预览里图片占高、代码围栏行数不同），做不到
        精确的行级映射；按 scrollbar 比例映射对 README 类文档已足够贴近，
        且行为可预期。预览内部的重渲染（外部变更、缩放）不走这里，
        仍由 _render_md_preview 原样保留预览滚动位置。
        """
        # 预览文档布局是惰性的：先强制完成整篇布局，scrollbar 范围才有效
        self._md_browser.document().size()
        esb = self.editor.verticalScrollBar()
        psb = self._md_browser.verticalScrollBar()
        src = esb if to_preview else psb
        self._md_scroll_target = to_preview
        self._md_fraction = src.value() / max(1, src.maximum())
        self._apply_md_scroll()
        # Correct after layout, cancelling automatically when the pane closes.
        self._md_adjust.start(0)

    def _apply_md_scroll(self):
        target = self._md_browser if self._md_scroll_target else self.editor
        bar = target.verticalScrollBar()
        bar.setValue(round(self._md_fraction * bar.maximum()))

    def _md_refit_tick(self):
        """视口 resize 防抖到点后的预览重渲染。

        两道闸：正在拖拽预览滚动条时顺延（重渲染会整个重建文档、重置
        滚动条，把拖到一半的拖拽直接打断——弹簧模式下点击预览就会触发
        resize，表现为"拖着拖着就断了"）；视口宽度没变时跳过（高度变化
        不影响图片按宽缩放，重渲染纯属浪费且会打断选区/滚动惯性）。
        """
        if not self._in_md_preview:
            return
        if (self._md_browser.verticalScrollBar().isSliderDown()
                or self._md_browser.horizontalScrollBar().isSliderDown()):
            self._md_refit_timer.start()   # 拖完这一下再渲染
            return
        if self._md_browser.viewport().width() == self._md_last_render_width:
            return
        # A width change only requires local table adjustments unless images need scaling.
        if not self._md_has_images:
            for table, widths in self._md_tables:
                if table not in self._md_browser.hidden_tables:
                    self._size_table(table, widths)
            self._md_last_render_width = self._md_browser.viewport().width()
            return
        self._render_md_preview()

    def _render_md_preview(self):
        """把编辑器缓冲区的 Markdown 源文本渲染到预览页（单向，只读）。

        baseUrl 指向文件所在目录，使相对路径的本地图片能显示（只读加载）。
        重渲染尽量保留预览页滚动位置（外部变更重载时不跳回顶部）。
        """
        self._md_live.stop()
        self._md_lines = None
        self._md_browser.folded_lines = {c.blockNumber() for c in self._fold_cursors.values()
                                         if not c.isNull() and c.document() is self.editor.document()}
        self._fold_cursors.clear()
        self._md_last_render_width = self._md_browser.viewport().width()
        self._missing_images = {}
        self._md_tables.clear()
        self._md_browser.hidden_tables.clear()
        self._md_last_full_edit = False
        self._md_has_images = False   # 由 _preload_md_images 遍历时重新判定
        doc = self._md_browser.document()
        if self._current_file:
            doc.setBaseUrl(QUrl.fromLocalFile(
                os.path.dirname(os.path.abspath(self._current_file)) + os.sep))
        scroll_pos = self._md_browser.verticalScrollBar().value()
        text = self.editor.toPlainText()
        # 超过默认预览阈值的大文档是用户手动切进来的：渲染要秒级，给个沙漏
        big = len(text) > _MD_AUTO_PREVIEW_MAX_BYTES
        if big:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            started = time.perf_counter()
            doc.setLayoutEnabled(False)
            try:
                self._render_md_document(doc, text)
            finally:
                doc.setLayoutEnabled(True)
            self._md_snapshot = text.split("\n")
            self._md_pending_edits.clear()
            self._md_browser.index_content()
            self._index_tasks()
            self._md_render_ms = int((time.perf_counter() - started) * 1000)
        finally:
            if big:
                QApplication.restoreOverrideCursor()
        self._md_browser.verticalScrollBar().setValue(scroll_pos)
        self._load_visible_images()
        self._populate_outline()

    def _render_md_document(self, doc, text: str):
        """setMarkdown + 全部排版后处理（_render_md_preview 的主体）。"""
        # MarkdownNoHTML：禁用原始 HTML 解析。否则正文里出现 <tag> 这类未闭合
        # HTML 时，Qt 会把其后的所有内容当 HTML 吞掉（文档从那里被截断）；
        # 禁用后 HTML 按字面文本显示，同时也杜绝了 HTML 注入的渲染面。
        doc.setMarkdown(
            text,
            QTextDocument.MarkdownFeature.MarkdownDialectGitHub
            | QTextDocument.MarkdownFeature.MarkdownNoHTML,
        )
        # 后处理各 pass 对预览文档做成百上千次 QTextCursor 编辑（剥标签、
        # 插 pad 块、插引用条、每个代码行插左内边距……）。文档一旦完成过
        # 布局（视口 resize / 缩放触发的重渲染就是这种情况），每次编辑都
        # 会让 QTextDocumentLayout 从改动处起重排全文 → 编辑次数 × 文档
        # 长度 = O(n²)：实测 466KB 的 markdown 重渲染要 35 秒，几 MB 的
        # 文件直接把 GUI 线程卡死（Ubuntu 上连窗口都关不掉）。整段包在
        # 一个 edit block 里：文档内容仍即时更新（各 pass 的遍历/读取不受
        # 影响），布局与 contentsChange 只在 endEditBlock 时合并通知一次。
        edit = QTextCursor(doc)
        edit.beginEditBlock()
        try:
            self._apply_image_widths(doc)
            self._inline_md_html_images(doc)
            self._apply_md_html_layout(doc)
            self._fit_md_images(doc)
            self._prepare_md_blocks(doc, text)
            self._polish_md_document(doc)
            self._preload_md_images(doc)
        finally:
            edit.endEditBlock()

    def _md_image_path(self, name):
        return markdown_assets.image_path(self._current_file, name)

    def _view_md_image(self, name):
        path = self._md_image_path(name)
        parent = self._focus_dialog or self
        image = QImage(path) if path else QImage()
        if image.isNull():
            QMessageBox.warning(parent, t('editor.error'), t('editor.read_error', error=name))
            return

        def context(dialog, point):
            menu = QMenu(dialog)
            self._md_image_actions(menu, dialog.paths[dialog.index], dialog.image)
            menu.exec(point)

        paths = list(dict.fromkeys(key[0] for _, _, key in self._image_rows))
        index = paths.index(path) if path in paths else 0
        viewer = MarkdownImageViewer(parent, image, os.path.basename(path), context, paths or [path])
        viewer.index = index
        viewer.open()

    def _md_image_actions(self, menu, path, image=None):
        import pasted_images_dialog

        def copy():
            original = image if image is not None else QImage(path)
            if original.isNull():
                QMessageBox.warning(self._focus_dialog or self, t('editor.error'),
                                    t('editor.read_error', error=path))
                return
            QApplication.clipboard().setImage(original)

        def open_default():
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
                QMessageBox.warning(self._focus_dialog or self, t('editor.error'),
                                    t('explorer.open_default_failed', name=os.path.basename(path)))

        menu.addAction(t('editor.copy_image'), copy)
        if (Path(path).suffix.lower() in _IMAGE_EXTENSIONS
                and Path(os.path.realpath(path)).suffix.lower() in _IMAGE_EXTENSIONS):
            menu.addAction(t('explorer.open_default'), open_default)
        key = {'darwin': 'finder', 'win32': 'explorer'}.get(sys.platform, 'file_manager')
        menu.addAction(t('explorer.reveal_in_' + key), lambda: pasted_images_dialog._reveal_in_file_manager(path))

    def _image_width_actions(self, menu, pos, name):
        if self.editor.isReadOnly() or self._md_live.isActive():
            return
        offset = self._md_browser.image_offset(pos)
        if offset < 0:
            return
        doc = self._md_browser.document()
        positions = []
        block = doc.begin()
        while block.isValid():
            if '\ufffc' in block.text():
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    fmt = frag.charFormat()
                    if fmt.isImageFormat() and QUrl(fmt.toImageFormat().name()) == QUrl(name):
                        positions.extend(range(frag.position(), frag.position() + frag.length()))
                    it += 1
            block = block.next()
        links = [link for link in markdown_source.links(self._md_snapshot)
                 if link.image and QUrl(link.destination.name) == QUrl(name)]
        if len(positions) != len(links) or offset not in positions:
            return
        link = links[positions.index(offset)]
        source = self.editor.document()
        revision = source.revision()
        line = self._md_snapshot[link.line]

        def set_width(reset=False):
            from PyQt6.QtWidgets import QInputDialog
            width = 0
            if not reset:
                size = QImageReader(self._md_image_path(name)).size()
                width, ok = QInputDialog.getInt(self._focus_dialog or self, t('editor.image_width'),
                                                t('editor.image_width'), max(1, size.width()), 1, 16384)
                if not ok:
                    return
            if (source is not self.editor.document() or source.revision() != revision
                    or source.findBlockByNumber(link.line).text() != line):
                return
            new = markdown_source.resize_image(line, link, width)
            if new and new != line:
                markdown_editing.replace_lines(self.editor, link.line, link.line + 1, [new])
                if self._md_live.isActive():
                    self._md_live.stop()
                    self._refresh_live_preview()
        menu.addAction(t('editor.image_width'), lambda: set_width())
        menu.addAction(t('editor.image_reset'), lambda: set_width(True))

    @staticmethod
    def _apply_image_widths(doc):
        changes = []
        block = doc.begin()
        while block.isValid():
            text = block.text()
            if '\ufffc{width=' in text:
                for match in markdown_source.IMAGE_WIDTH.finditer(text):
                    if not match.start() or text[match.start() - 1] != '\ufffc':
                        continue
                    pos = block.position() + utf16_length(text[:match.start()])
                    c = QTextCursor(block)
                    c.setPosition(pos)
                    if c.charFormat().isImageFormat():
                        changes.append((pos, len(match[0]), min(16384, int(match[1]))))
            block = block.next()
        for pos, length, width in reversed(changes):
            c = QTextCursor(doc)
            c.setPosition(pos)
            fmt = c.charFormat().toImageFormat()
            c.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
            c.removeSelectedText()
            c.setPosition(pos - 1, QTextCursor.MoveMode.KeepAnchor)
            fmt.setWidth(width)
            c.setCharFormat(fmt)

    def _fit_md_images(self, doc):
        """把宽于视口的内嵌图片等比缩到视口宽（GitHub 风格），消除横向滚动。

        只缩不放：窄图保持原尺寸/显式尺寸。natural 尺寸用 QImageReader
        只读文件头，不解码整图。视口 resize 时由防抖重渲染重新计算。
        """
        avail = float(self._md_browser.viewport().width()
                      - 2 * doc.documentMargin() - 8)
        # Keep intrinsic dimensions even before the initial splitter layout.
        if avail < 100:
            avail = float('inf')

        fits = []   # (pos, len, new_fmt)
        missing = []
        seen = {}
        block = doc.begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                cf = frag.charFormat()
                if cf.isImageFormat():
                    fmt = cf.toImageFormat()
                    w, h = fmt.width(), fmt.height()
                    name = fmt.name()
                    self._md_has_images = True
                    path = self._md_image_path(name)
                    size = QImageReader(path).size() if path else QSize()
                    if not size.isValid() and not QUrl(name).scheme():
                        index = seen.get(name, 0)
                        seen[name] = index + 1
                        missing.append((frag.position(), name, index))
                        it += 1
                        continue
                    if w <= 0:
                        if not size.isValid():
                            it += 1
                            continue
                        w = float(size.width())
                        if h <= 0:
                            h = float(size.height())
                        else:
                            h = 0.0  # 显式高度 + 自然宽度的组合极罕见，交给 Qt
                    if size.isValid():
                        # Reserve exact space before any pixels are decoded.
                        nf = QTextImageFormat(fmt)
                        nf.setWidth(min(w, avail))
                        natural_h = h if h > 0 else size.height() * w / max(1, size.width())
                        nf.setHeight(natural_h * min(1., avail / max(1., w)))
                        fits.append((frag.position(), frag.length(), nf))
                it += 1
            block = block.next()

        for pos, ln, nf in fits:
            c = QTextCursor(doc)
            c.setPosition(pos)
            c.setPosition(pos + ln, QTextCursor.MoveMode.KeepAnchor)
            c.setCharFormat(nf)

        for pos, name, index in reversed(missing):
            cursor = QTextCursor(doc)
            cursor.setPosition(pos)
            cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
            key = 'missing-image:' + str(pos)
            self._missing_images[key] = (name, index)
            fmt = QTextCharFormat()
            fmt.setAnchor(True)
            fmt.setAnchorHref(key)
            fmt.setFontUnderline(True)
            label = os.path.basename(QUrl(name).path()) or name
            cursor.insertText(f"⚠ {t('editor.missing_image')} · {label} · {t('editor.relink')}", fmt)

    def _relink_image(self, name, index):
        if self.editor.isReadOnly():
            return
        doc = self.editor.document()
        root = os.path.dirname(os.path.abspath(self._current_file))
        if self._md_live.isActive():
            self._md_live.stop()
            self._refresh_live_preview()
            return
        # Match only destinations, never replace alt text or paths in code samples.
        matches = []
        for dest in markdown_source.images(self._md_snapshot):
            if QUrl(dest.name) == QUrl(name):
                text = self._md_snapshot[dest.line]
                block = doc.findBlockByNumber(dest.line)
                start = block.position() + utf16_length(text[:dest.start])
                matches.append((start, utf16_length(text[dest.start:dest.end])))
        if index >= len(matches) or len(matches) != sum(n == name for n, _ in self._missing_images.values()):
            line = next((n for n, text in enumerate(self._md_snapshot, 1) if name in text), 1)
            if self._focus_dialog:
                self._focus_dialog.reject()
            self.goto_line(line)
            return
        revision = doc.revision()
        parent = self._focus_dialog or self
        path, _ = QFileDialog.getOpenFileName(parent, t('editor.relink'), root,
                                              ' '.join('*' + ext for ext in sorted(_IMAGE_EXTENSIONS)))
        if not path or doc is not self.editor.document() or revision != doc.revision():
            return
        if not QImageReader(path).canRead():
            QMessageBox.warning(parent, t('editor.error'), t('editor.read_error', error=path))
            return
        try:
            reference = quote(Path(os.path.relpath(path, root)).as_posix(), safe='/.-_')
        except ValueError:  # Windows drive boundary
            reference = QUrl.fromLocalFile(path).toString(QUrl.ComponentFormattingOption.FullyEncoded)
        start, length = matches[index]
        cursor = QTextCursor(doc)
        cursor.setPosition(start)
        cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(reference)

    def _preload_md_images(self, doc):
        """Index local images and suppress Qt's unbounded full-resolution cache."""
        self._image_timer.stop()
        self._image_rows = []
        self._loaded_images = set()
        if not self._md_has_images:
            self._md_img_cache.clear()
            return
        dpr = self._md_browser.devicePixelRatioF() or 1.
        block = doc.begin()
        while block.isValid():
            if '\ufffc' in block.text():
                it = block.begin()
                while not it.atEnd():
                    cf = it.fragment().charFormat()
                    it += 1
                    if not cf.isImageFormat():
                        continue
                    fmt = cf.toImageFormat()
                    path = self._md_image_path(fmt.name())
                    if not path:
                        continue
                    try:
                        stamp = os.stat(path).st_mtime_ns
                    except OSError:
                        continue
                    url = doc.baseUrl().resolved(QUrl(fmt.name()))
                    key = (path, stamp, round(fmt.width() * dpr))
                    self._image_rows.append((block.blockNumber(), url, key))
                    doc.addResource(QTextDocument.ResourceType.ImageResource, url, self._placeholder())
            block = block.next()

    @staticmethod
    def _placeholder():
        image = QImage(1, 1, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        return image

    def _queue_visible_images(self):
        if self._image_rows and not self._image_timer.isActive():
            self._image_timer.start(16)

    def _load_visible_images(self):
        if not self._image_rows:
            self._md_img_cache.clear()
            return
        if not self._in_md_preview:
            return
        view = self._md_browser
        doc = view.document()
        height = view.viewport().height()
        x = view.viewport().width() // 2
        first = view.cursorForPosition(QPoint(x, -height // 2)).blockNumber()
        last = view.cursorForPosition(QPoint(x, height * 2)).blockNumber()
        rows = self._image_rows
        lo = max(0, bisect_left(rows, (first,)) - 1)
        hi = bisect_left(rows, (last + 1,)) + 1
        active = {}
        keep = set()
        decoded = 0
        for number, url, key in rows[lo:hi]:
            if url in keep or not doc.findBlockByNumber(number).isVisible():
                continue
            image = active.get(key) or self._md_img_cache.get(key)
            if image is None:
                if decoded >= 4:
                    self._queue_visible_images()
                    continue
                path, _, width = key
                reader = QImageReader(path)
                size = reader.size()
                if 0 < width < size.width():
                    reader.setScaledSize(size.scaled(width, 100000, Qt.AspectRatioMode.KeepAspectRatio))
                image = reader.read()
                if image.isNull():
                    continue
                decoded += 1
            active[key] = image
            keep.add(url)
            if url not in self._loaded_images:
                doc.addResource(QTextDocument.ResourceType.ImageResource, url, image)
        for url in self._loaded_images - keep:
            doc.addResource(QTextDocument.ResourceType.ImageResource, url, self._placeholder())
        if keep != self._loaded_images:
            view.viewport().update()
        self._loaded_images = keep
        self._md_img_cache = active

    # 匹配按字面显示的 <img ...> 标签（NoHTML 模式的产物）及其属性
    _MD_IMG_TAG_RE = re.compile(r'<img\b[^<>]*?>', re.IGNORECASE)
    _MD_IMG_ATTR_RE = re.compile(
        r'''(\w+)\s*=\s*(?:"([^"]*)"|'([^']*)')''')

    def _inline_md_html_images(self, doc):
        """把 NoHTML 模式下按字面显示的 <img> 标签替换成真正的内嵌图片。

        MarkdownNoHTML 是防截断/防注入的刚需（见 _render_md_preview），但
        README 常用 <img width=...> 控制图片尺寸。这里不引入 HTML 引擎，
        只把 <img> 文本换成 QTextImageFormat 内嵌图——加载走 baseUrl 相对
        路径的只读通道，与 markdown ![]() 图片完全同一条路，width/height
        属性映射到图片格式。代码块/行内代码里的 <img> 是示例代码，不动。
        """
        def _overlaps_mono(blk, start, end):
            it = blk.begin()
            while not it.atEnd():
                frag = it.fragment()
                fs = frag.position() - blk.position()
                if (frag.charFormat().fontFixedPitch()
                        and fs < end and start < fs + frag.length()):
                    return True
                it += 1
            return False

        replacements = []
        block = doc.begin()
        while block.isValid():
            bf = block.blockFormat()
            is_code = (bf.hasProperty(QTextFormat.Property.BlockCodeFence)
                       or bf.hasProperty(
                           QTextFormat.Property.BlockCodeLanguage)
                       or bf.nonBreakableLines())
            if not is_code:
                text = block.text()
                for m in self._MD_IMG_TAG_RE.finditer(text):
                    start = utf16_length(text[:m.start()])
                    end = start + utf16_length(m[0])
                    if _overlaps_mono(block, start, end):
                        continue
                    attrs = {k.lower(): (v1 if v1 is not None else v2)
                             for k, v1, v2 in
                             self._MD_IMG_ATTR_RE.findall(m.group(0))}
                    src = attrs.get('src')
                    if not src:
                        continue
                    fmt = QTextImageFormat()
                    fmt.setName(src)
                    for attr, setter in (('width', fmt.setWidth),
                                         ('height', fmt.setHeight)):
                        val = (attrs.get(attr) or '').rstrip('px')
                        if val.isdigit():
                            setter(float(val))
                    replacements.append((block.position() + start, block.position() + end, fmt))
            block = block.next()

        # 从后往前替换，避免前面的替换使后面记录的位置失效
        for start, end, fmt in reversed(replacements):
            c = QTextCursor(doc)
            c.setPosition(start)
            c.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            c.removeSelectedText()
            c.insertImage(fmt)

    # <br> 换行标签；块首的容器开标签 / 块尾的闭标签；同块内成对的“<p>内容</p>”。
    # 注意 markdown 会把相邻行合并进同一段落：
    #   <div align="center">\n<img ...> → 一个 block「<div ...> ￼」
    #   **text**\n</div>              → 一个 block「text </div>」
    # 所以容器标签按“块首前缀/块尾后缀”识别，而不是按独占一行识别。
    _MD_BR_RE = re.compile(r'<br\s*/?>', re.IGNORECASE)
    _MD_TAG_OPEN_RE = re.compile(
        r'^\s*<(div|p|center|section)\b([^<>]*)>\s*', re.IGNORECASE)
    _MD_TAG_CLOSE_RE = re.compile(
        r'\s*</(div|p|center|section)\s*>\s*$', re.IGNORECASE)
    _MD_TAG_WRAP_RE = re.compile(
        r'^\s*(<(div|p|center|section)\b[^<>]*>)\s*(\S.*?)\s*(</\2\s*>)\s*$',
        re.IGNORECASE)
    _MD_ALIGN_ATTR_RE = re.compile(
        r'''align\s*=\s*["']?(center|left|right|justify)''', re.IGNORECASE)
    # HTML 注释（README 模板里常见）。跨空行的注释开闭会落在不同 block，
    # 配不上就保持字面——与容器标签同策略
    _MD_COMMENT_RE = re.compile(r'<!--.*?-->', re.DOTALL)

    def _apply_md_html_layout(self, doc):
        """把字面显示的 <br> 与对齐容器标签还原成对应排版（NoHTML 白名单第二批）。

        - <br> → 行分隔符 U+2028（同段内换行）
        - <div/p/center/section ...> ... </...> 容器：剥掉标签文本，按 align
          属性（<center> 视为居中）给 开块..闭块 范围内的 block 设对齐；
          没有 align 的容器只剥标签。剥完为空的 block 整行删除。
          开闭配不上对的标签保持字面显示不动。
        同样只做文本→格式的等价替换；代码块/行内代码里的标签是示例，不动。
        """
        aligns = {'center': Qt.AlignmentFlag.AlignHCenter,
                  'left': Qt.AlignmentFlag.AlignLeft,
                  'right': Qt.AlignmentFlag.AlignRight,
                  'justify': Qt.AlignmentFlag.AlignJustify}

        def _overlaps_mono(blk, start, end):
            it = blk.begin()
            while not it.atEnd():
                frag = it.fragment()
                fs = frag.position() - blk.position()
                if (frag.charFormat().fontFixedPitch()
                        and fs < end and start < fs + frag.length()):
                    return True
                it += 1
            return False

        def _container_align(open_tag_text, tag_name):
            am = self._MD_ALIGN_ATTR_RE.search(open_tag_text)
            if am:
                return aligns.get(am.group(1).lower())
            return aligns['center'] if tag_name.lower() == 'center' else None

        # 第一遍只收集，不动文档：blocks 快照、文本删改、对齐 op、容器开闭配对。
        # 开标签的剥除挂在 opens 栈上，配对成功才生效——不配对保持字面。
        blocks = []       # (pos, length, is_code, in_table)
        edits = []        # (start, end, replacement)
        align_ops = []    # (block_pos, AlignmentFlag)
        opens = []        # 栈: (tag, align_or_None, block_idx, strip_edit)
        pairs = []        # (open_idx, close_idx, align, [strip_edits])
        comment_blocks = []   # 剥掉注释后整块为空 → 整行删
        last_pos = 0

        block = doc.begin()
        while block.isValid():
            bf = block.blockFormat()
            is_code = (bf.hasProperty(QTextFormat.Property.BlockCodeFence)
                       or bf.hasProperty(
                           QTextFormat.Property.BlockCodeLanguage)
                       or bf.nonBreakableLines())
            in_table = QTextCursor(block).currentTable() is not None
            idx = len(blocks)
            blocks.append((block.position(), block.length(),
                           is_code, in_table))
            last_pos = block.position() + block.length()
            if is_code:
                block = block.next()
                continue
            text = block.text()
            p = block.position()

            # HTML 注释剥离。后续容器/br 匹配全部基于 masked（注释区替换成
            # 等长空格）：注释内的标签/<br> 是被注释掉的内容，不该生效，
            # 且等长屏蔽保证 masked 上的匹配位置与原文一一对应
            comment_spans = [
                (m.start(), m.end())
                for m in self._MD_COMMENT_RE.finditer(text)
                if not _overlaps_mono(block, m.start(), m.end())
            ]
            masked = text
            for cs, ce in comment_spans:
                masked = masked[:cs] + ' ' * (ce - cs) + masked[ce:]
            if comment_spans:
                if not masked.strip():
                    # 整块只有注释 → 整行删，不留空段落
                    comment_blocks.append(idx)
                    block = block.next()
                    continue
                for cs, ce in comment_spans:
                    edits.append((p + cs, p + ce, ''))

            # 同块既有注释又有容器标签的组合极罕见；两者的删除区间可能
            # 交叠（先删注释会使外层区间失效）→ 该块只剥注释、容器保持字面
            if comment_spans:
                wm = om = cm = None
            else:
                wm = self._MD_TAG_WRAP_RE.match(masked)
                om = self._MD_TAG_OPEN_RE.match(masked)
                cm = self._MD_TAG_CLOSE_RE.search(masked)
            if wm and not _overlaps_mono(block, 0, len(text)):
                # 同块成对：剥首尾标签（连同内侧空白），本块按 align 对齐
                flag = _container_align(wm.group(1), wm.group(2))
                if flag is not None:
                    align_ops.append((p, flag))
                edits.append((p + wm.start(1), p + wm.start(3), ''))
                edits.append((p + wm.end(3), p + wm.end(4), ''))
            elif om and not _overlaps_mono(block, om.start(), om.end()):
                flag = _container_align(om.group(0), om.group(1))
                if text[om.end():].strip():
                    strip = ('range', idx, p + om.start(), p + om.end())
                else:
                    strip = ('block', idx)   # 剥完为空 → 整行删
                opens.append((om.group(1).lower(), flag, idx, strip))
            elif cm and not _overlaps_mono(block, cm.start(), cm.end()):
                tag = cm.group(1).lower()
                # 就近配对同名开标签；配不上则保持字面
                for k in range(len(opens) - 1, -1, -1):
                    if opens[k][0] == tag:
                        if text[:cm.start()].strip():
                            strip = ('range', idx, p + cm.start(),
                                     p + cm.end())
                        else:
                            strip = ('block', idx)
                        pairs.append((opens[k][2], idx, opens[k][1],
                                      [opens[k][3], strip]))
                        del opens[k:]   # 更晚的未闭合标签一并放弃
                        break
            for m in self._MD_BR_RE.finditer(masked):
                if not _overlaps_mono(block, m.start(), m.end()):
                    edits.append((p + m.start(), p + m.end(),
                                  '\u2028'))  # 行分隔符：段内换行
            block = block.next()

        doc_end = last_pos - 1   # 最后一个 block 的 length 含文档终结符
        deleted = set()

        def _delete_block(bidx):
            """整行删（含分隔符；末 block 改吃前导分隔符）"""
            if bidx in deleted:
                return
            deleted.add(bidx)
            pos, length, _, _ = blocks[bidx]
            if pos + length > doc_end:
                edits.append((max(0, pos - 1), doc_end, ''))
            else:
                edits.append((pos, pos + length, ''))

        for bidx in comment_blocks:
            _delete_block(bidx)
        for open_idx, close_idx, flag, strips in pairs:
            for strip in strips:
                if strip[0] == 'block':
                    _delete_block(strip[1])
                else:
                    edits.append((strip[2], strip[3], ''))
            if flag is not None:
                # 开/闭标签与内容可能共享 block，范围取两端闭区间
                for bidx in range(open_idx, close_idx + 1):
                    pos, _, is_code, in_table = blocks[bidx]
                    if not is_code and not in_table and bidx not in deleted:
                        align_ops.append((pos, flag))

        # 先设对齐（不移动文本），再从后往前做文本删改
        for pos, flag in align_ops:
            abf = QTextBlockFormat()
            abf.setAlignment(flag)
            c = QTextCursor(doc)
            c.setPosition(pos)
            c.mergeBlockFormat(abf)
        for start, end, repl in sorted(edits, reverse=True):
            c = QTextCursor(doc)
            c.setPosition(start)
            c.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            c.removeSelectedText()
            if repl:
                c.insertText(repl)

    # 代码块 padding 块的标记属性（UserProperty 起始位，值 'top'/'bottom'）
    _MD_PAD_PROP = PAD

    def _prepare_md_blocks(self, doc, text):
        """排版结构准备（在精修之前做的文档手术，仅预览文档）。

        1. 代码块面板内边距：Qt 的块背景不含 padding，在每个代码围栏
           前后插入一个固定高度的空块（带同款底色）充当上下内边距，
           视觉上等价 GitHub 的代码面板。空块用 UserProperty 标记，
           精修 pass 据此设置高度/边距。
        2. 引用块左侧竖条：Qt 块格式没有单边 border，在每个引用块行首
           插入 U+258E（▎）字符染成边框色——GitHub 引用条的近似。
        文本插入只发生在预览文档，不触碰编辑器缓冲区。
        """
        def _is_code(blk):
            if not blk.isValid():
                return False
            f = blk.blockFormat()
            return (f.hasProperty(QTextFormat.Property.BlockCodeFence)
                    or f.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                    or f.nonBreakableLines())

        def _lang(blk):
            return blk.blockFormat().stringProperty(
                QTextFormat.Property.BlockCodeLanguage)

        # 收集：代码围栏（连续同语言 code 块）与引用块，全部先收集后修改
        runs = []      # (first_pos, last_block_end_pos, indent)
        quotes = []    # block_pos
        code_line_starts = []   # 每个代码行行首位置（插入左内边距空格用）
        sections = iter(fenced_sections(text.split("\n")))
        openers = {}
        section = next(sections, None)
        block = doc.begin()
        while block.isValid():
            if not _is_code(block):
                if block.blockFormat().hasProperty(QTextFormat.Property.BlockQuoteLevel):
                    quotes.append(block.position())
                block = block.next()
                continue

            first = block
            # Qt may merge neighbouring fences with the same language. Verify
            # each line before using a source boundary, including repeated lines.
            matched = 0
            # Qt omits a fence containing only empty lines.
            while section and not any(section[2]) and block.text():
                section = next(sections, None)
            body = section[2] if section else ()
            # Qt may discard leading empty lines in a fence.
            while matched < len(body) and not body[matched] and block.text():
                matched += 1
            while True:
                code_line_starts.append(block.position())
                if matched < len(body) and body[matched].strip() == block.text().strip():
                    matched += 1
                    if matched == len(body):
                        openers[first.position()] = section[0]
                        section = next(sections, None)
                        break
                else:
                    matched = len(body)
                nxt = block.next()
                if not _is_code(nxt) or _lang(nxt) != _lang(first):
                    break
                block = nxt
            runs.append((first.position(), block.position() + block.length() - 1,
                         first.blockFormat().indent()))
            block = block.next()

        # 从后往前做插入，避免位置失效
        edits = []   # (pos, kind, indent)
        for first_pos, last_end, indent in runs:
            edits.append((last_end, 'pad-bottom', indent))
            if first_pos > 0:
                edits.append((first_pos - 1, 'pad-top', indent))
            else:
                edits.append((0, 'first-header', indent))
        for qpos in quotes:
            edits.append((qpos, 'quote-bar', 0))
        for cpos in code_line_starts:
            if cpos:  # position zero moves when inserting the first header
                edits.append((cpos, 'code-left-pad', 0))
        edits.sort(reverse=True)

        bar_fmt = QTextCharFormat()
        bar_fmt.setForeground(QColor(self.theme.get('border', '#3d3d5c')))
        # pad 块用小字号控制高度（空块行高跟随块字符格式的字体）。
        # 不能用 LineHeight FixedHeight：布局占整行高、绘制只画固定高度，
        # 面板区域会整体错位出现「代码行被裁半」的假象（实测踩过）
        pad_char = QTextCharFormat()
        pad_char.setFontPointSize(max(4.0, (self._editor_point_size + 1) * 0.42))
        for pos, kind, indent in edits:
            c = QTextCursor(doc)
            c.setPosition(pos)
            if kind == 'quote-bar':
                c.insertText('▎ ', bar_fmt)
            elif kind == 'code-left-pad':
                # 面板左内边距：textIndent 会把含 CJK 行的块背景一并右移
                # 造成左缘缺口，改插两个真实空格（仅预览文档；从预览复制
                # 会带统一的两格前导空格，相对缩进不受影响）
                c.insertText('  ')
            else:
                nbf = QTextBlockFormat()
                nbf.setProperty(self._MD_PAD_PROP,
                                'top' if kind == 'pad-top' else 'bottom')
                nbf.setIndent(indent)   # 与围栏同缩进，面板左缘对齐
                if kind in ('pad-top', 'first-header'):
                    start = 0 if kind == 'first-header' else pos + 1
                    if start in openers:
                        nbf.setProperty(FENCE_LINE, openers[start])
                if kind == 'first-header':
                    original = c.blockFormat()
                    nbf.setProperty(self._MD_PAD_PROP, 'top')
                    c.setBlockFormat(nbf)
                    c.setBlockCharFormat(pad_char)
                    c.insertBlock(original)
                    c.insertText('  ')
                else:
                    c.insertBlock(nbf, pad_char)

    # 标题排版表：级别 → (字号倍率, 上留白, 下留白)，留白以正文字号为单位。
    # 仿 GitHub 阅读视图的比例：H1 约 1.7 倍正文而非 Qt 默认的 2 倍。
    _MD_HEADING_STYLE = {
        1: (1.70, 1.5, 0.65),
        2: (1.40, 1.3, 0.55),
        3: (1.20, 1.1, 0.45),
        4: (1.05, 1.0, 0.40),
        5: (0.95, 1.0, 0.40),
        6: (0.85, 1.0, 0.40),
    }

    def _size_table(self, table, widths):
        """Keep short words intact and use less padding in narrow previews."""
        width = max(100, self._md_browser.viewport().width() - 10)
        base = self._editor_point_size + 1
        compact = width < sum(widths) + len(widths) * (base + 2)
        padding = base * (.16 if compact else .5)
        scale = max(.85, min(1, (width - (2 * padding + 2) * len(widths))
                               / max(1, sum(widths))))
        tf = table.format()
        previous = tf.doubleProperty(QTextFormat.Property.UserProperty + 12) or 1.0
        if table.rows() * table.columns() > 4000:
            # Avoid formatting every cell again on each resize of a large grid.
            scale = 1.0
        if scale != previous:
            char = QTextCharFormat()
            char.setFontPointSize(base * scale)
            cursor = table.firstCursorPosition()
            cursor.beginEditBlock()
            try:
                for row in range(table.rows()):
                    for col in range(table.columns()):
                        cell = table.cellAt(row, col)
                        selection = cell.firstCursorPosition()
                        selection.setPosition(cell.lastCursorPosition().position(),
                                              QTextCursor.MoveMode.KeepAnchor)
                        selection.mergeCharFormat(char)
            finally:
                cursor.endEditBlock()
        tf.setProperty(QTextFormat.Property.UserProperty + 12, scale)
        # Keep compact tables fitted, but stop shrinking very wide tables.
        minimum = sum(max(base * 4, n * .85) for n in widths) + (2 * padding + 2) * len(widths)
        if minimum > width and len(widths) >= 7:
            if len(widths) >= 20:
                minimum = max(minimum, base * 6 * len(widths))
            tf.setWidth(QTextLength(QTextLength.Type.FixedLength, minimum))
        else:
            tf.setWidth(QTextLength(QTextLength.Type.VariableLength, 0))
        tf.setCellPadding(padding)
        if tf != table.format():
            table.setFormat(tf)

    def _mixed_spacing(self, doc):
        if doc.characterCount() >= 100_000:
            return None
        spacing = QTextCharFormat()
        spacing.setFontLetterSpacingType(QFont.SpacingType.AbsoluteSpacing)
        spacing.setFontLetterSpacing((self._editor_point_size + 1) * .16)
        return spacing

    def _polish_md_document(self, doc, export_theme=None):
        """setMarkdown 之后的排版精修（只改预览文档的显示格式，不碰编辑器缓冲区）。

        Qt 原生 markdown 排版直接看很粗糙：H1 是正文 2 倍大且上下零留白、
        全文无行距、代码块无底色、引用块左右各硬缩进 40px、表格是零内边距
        的默认灰线。这里逐 block 重排：标题按倍率表收敛并加留白、正文/列表
        加行距与段距、代码块加底色和等宽字号、行内代码加底色小片、引用块
        改浅色窄缩进、表格加内边距。字号全部相对正文字号计算，缩放时
        set_editor_point_size 会重渲染，各级字号随之重算。
        """
        theme = export_theme or self.theme
        base = float(self._editor_point_size + 1)   # 与 QSS 里预览正文字号一致
        heading_fg = QColor(theme.get('text', '#eaeaea'))
        dim_fg = QColor(theme.get('text_dim', '#888888'))
        editor_bg = QColor(theme.get('terminal_bg', '#282c34'))
        code_bg = code_background(theme)
        subtle_bg = QColor(*(round((a + b) / 2) for a, b in
                            zip(editor_bg.getRgb()[:3], code_bg.getRgb()[:3])))
        dim_fg = readable_color(dim_fg, subtle_bg, 5.5)
        accent = theme.get('accent', '#667eea')
        link_fg = readable_color(accent, editor_bg, 5.0)
        quote_link = readable_color(accent, subtle_bg, 5.0)
        inline_fg = readable_color(heading_fg, code_bg, 6.0)
        spacing = self._mixed_spacing(doc)
        mono_families = self.editor.font().families() or default_editor_font().families()
        prop_h = QTextBlockFormat.LineHeightTypes.ProportionalHeight.value

        def _is_code_block(blk):
            if not blk.isValid():
                return False
            f = blk.blockFormat()
            return (f.hasProperty(QTextFormat.Property.BlockCodeFence)
                    or f.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                    or f.nonBreakableLines())

        edit_cursor = QTextCursor(doc)
        edit_cursor.beginEditBlock()
        block = doc.begin()
        while block.isValid():
            bf = block.blockFormat()
            lvl = bf.headingLevel()
            sel = QTextCursor(block)
            sel.movePosition(QTextCursor.MoveOperation.EndOfBlock,
                             QTextCursor.MoveMode.KeepAnchor)
            nbf = QTextBlockFormat()

            if lvl:
                scale, top, bottom = self._MD_HEADING_STYLE.get(
                    lvl, (1.0, 1.0, 0.4))
                # FontSizeAdjustment（h1 高达 2 倍）只要存在就会盖过显式字号，
                # 而 mergeCharFormat 删不掉属性 → 逐 fragment 复制原格式、
                # clearProperty 后整体替换（保留链接/行内代码等其余属性）。
                # 先收集再应用：改格式会分裂/合并 fragment，边遍历边改会使
                # 迭代器失效
                frags = []
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    frags.append((frag.position(), frag.length(),
                                  QTextCharFormat(frag.charFormat())))
                    it += 1
                for fpos, flen, hcf in frags:
                    hcf.clearProperty(
                        QTextFormat.Property.FontSizeAdjustment)
                    hcf.setFontPointSize(base * scale)
                    hcf.setFontWeight(QFont.Weight.Bold if lvl <= 2
                                      else QFont.Weight.DemiBold)
                    hcf.setForeground(link_fg if hcf.isAnchor() else heading_fg)
                    fsel = QTextCursor(doc)
                    fsel.setPosition(fpos)
                    fsel.setPosition(fpos + flen,
                                     QTextCursor.MoveMode.KeepAnchor)
                    fsel.setCharFormat(hcf)
                nbf.setTopMargin(base * top)
                nbf.setBottomMargin(base * bottom)
                nbf.setLineHeight(125, prop_h)
            elif block.blockFormat().hasProperty(self._MD_PAD_PROP):
                # 代码面板的上/下内边距块（_prepare_md_blocks 插入）：
                # 固定小高度 + 代码底色；外边距承接整个围栏的段间距
                kind = block.blockFormat().stringProperty(self._MD_PAD_PROP)
                nbf.setBackground(code_bg)
                if kind == 'top':
                    header_font = QTextCharFormat()
                    header_font.setFontPointSize(base * 1.25)
                    sel.setBlockCharFormat(header_font)
                nbf.setTopMargin(base * 0.7 if kind == 'top' else 0.0)
                nbf.setBottomMargin(base * 0.7 if kind == 'bottom' else 0.0)
            elif _is_code_block(block):
                # 代码块每行一个 block：整片底色相连，行首缩进当左内边距用。
                # 上下外边距由 _prepare_md_blocks 插入的 padding 块承接
                # （它们同时充当面板的上下内边距），本体全部归零。
                # 不能加比例行距——多出的行间空隙不带底色会切断底色片
                nbf.setBackground(code_bg)
                # 不用 textIndent 做左内边距：含 CJK/破折号的行会把块背景
                # 一并右移 textIndent 宽度（纯 ASCII 行不移），面板左缘出现
                # 参差缺口。左内边距改由每行行首的真实空格观感承担（无）
                # ——保持背景完全平齐优先
                nbf.setNonBreakableLines(False)
                nbf.setTextIndent(0.0)
                nbf.setTopMargin(0.0)
                nbf.setBottomMargin(0.0)
                ccf = QTextCharFormat()
                ccf.setFontFamilies(mono_families)
                ccf.setFontPointSize(base * 0.9)
                sel.mergeCharFormat(ccf)
            elif bf.hasProperty(QTextFormat.Property.BlockQuoteLevel):
                # GitHub 式引用：行首 ▎竖条（_prepare_md_blocks 插入）+
                # 暗色文字 + 小缩进
                qlvl = max(1, bf.intProperty(QTextFormat.Property.BlockQuoteLevel))
                nbf.setLeftMargin(base * 0.4 * qlvl)
                nbf.setRightMargin(0.0)
                nbf.setTopMargin(base * 0.4)
                nbf.setBottomMargin(base * 0.4)
                nbf.setLineHeight(150, prop_h)
                nbf.setBackground(subtle_bg)
                qcf = QTextCharFormat()
                qcf.setForeground(dim_fg)
                sel.mergeCharFormat(qcf)
                if block.text().startswith('▎'):
                    bar = QTextCursor(block)
                    bar.movePosition(QTextCursor.MoveOperation.NextCharacter,
                                     QTextCursor.MoveMode.KeepAnchor)
                    qcf.setForeground(QColor(theme.get('accent', '#667eea')))
                    bar.mergeCharFormat(qcf)
            elif bf.hasProperty(
                    QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
                nbf.setTopMargin(base * 0.9)
                nbf.setBottomMargin(base * 0.9)
            elif QTextCursor(block).currentTable() is not None:
                if not block.text():
                    # Qt 导入怪癖：表格前若紧跟引用块等结构，帧分隔的空 block
                    # 会留在第一个单元格里，把表头文字顶下去一行 → 压成 1px
                    nbf.setLineHeight(
                        1.0,
                        QTextBlockFormat.LineHeightTypes.FixedHeight.value)
                    nbf.setTopMargin(0.0)
                    nbf.setBottomMargin(0.0)
                else:
                    # 单元格正文：行距略收紧，别带上段落的大段距
                    nbf.setLineHeight(135, prop_h)
                    nbf.setTopMargin(2.0)
                    nbf.setBottomMargin(2.0)
            elif block.textList() is not None:
                nbf.setLineHeight(150, prop_h)
                nbf.setTopMargin(base * 0.15)
                nbf.setBottomMargin(base * 0.15)
                nbf.setLeftMargin(base * 0.5)   # 列表整体右移，靠近 GitHub 缩进
            elif not block.text().strip():
                # 结构分隔用的空 block（引用/表格后 Qt 会插一个）：不占空间
                nbf.setTopMargin(0.0)
                nbf.setBottomMargin(0.0)
            else:
                style = self._reading_style if self._focus_dialog else {}
                nbf.setLineHeight(style.get('lines', 158), prop_h)
                nbf.setTopMargin(0.0)
                nbf.setBottomMargin(base * style.get('spacing', 60) / 100)
            # 含内嵌图片（U+FFFC）的行禁用比例行距：Qt 按“行内最高元素×比例”
            # 算行高，多出的百分比全是空白——大图下方会凭空出现整屏空隙
            if '\ufffc' in block.text():  # ObjectReplacementCharacter 即内嵌图
                nbf.clearProperty(QTextFormat.Property.LineHeight)
                # LineHeightType 必须一起清：只清高度会留下
                # “Proportional + 0%”，整行塌成零高、图片压到后续内容上
                nbf.clearProperty(QTextFormat.Property.LineHeightType)
            sel.mergeBlockFormat(nbf)

            # 行内元素精修（整块代码已在上面处理，标题的 fragment 已整体替换）：
            # 行内代码 → 等宽小片 + 底色 + 提亮；链接 → 主题 accent 色
            # （QSS 样式表下 palette 的 Link 色不生效，锚点会渲染成默认纯蓝）
            if not _is_code_block(block) and not lvl:
                patches = []   # 先收集再应用，理由同标题分支
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    fcf = frag.charFormat()
                    patch = None
                    if fcf.fontFixedPitch():
                        patch = QTextCharFormat()
                        patch.setBackground(code_bg)
                        patch.setForeground(inline_fg)
                        patch.setFontFamilies(mono_families)
                        patch.setFontPointSize(base * 0.96)
                    elif fcf.isAnchor():
                        patch = QTextCharFormat()
                        patch.setForeground(quote_link if bf.hasProperty(
                            QTextFormat.Property.BlockQuoteLevel) else link_fg)
                        patch.setFontUnderline(True)
                    if spacing is not None and not fcf.fontFixedPitch():
                        for offset in mixed_offsets(frag.text(), frag.position()):
                            patches.append((offset, 1, spacing))
                    if patch is not None:
                        patches.append(
                            (frag.position(), frag.length(), patch))
                    it += 1
                for fpos, flen, patch in patches:
                    fsel = QTextCursor(doc)
                    fsel.setPosition(fpos)
                    fsel.setPosition(fpos + flen,
                                     QTextCursor.MoveMode.KeepAnchor)
                    fsel.mergeCharFormat(patch)
            block = block.next()

        # 表格：默认零内边距 + 2px 缝隙灰线 → 实线边框 + 内边距 + 上下留白
        border_col = QColor(theme.get('border', '#3d3d5c'))

        def _fix_tables(frame):
            for child in frame.childFrames():
                _fix_tables(child)
                if isinstance(child, QTextTable):
                    tf = child.format()
                    widths = [0] * child.columns()
                    # Sample a bounded number of rows so large tables stay responsive.
                    for r in range(min(32, child.rows())):
                        for col in range(child.columns()):
                            cell = child.cellAt(r, col)
                            start = cell.firstCursorPosition()
                            words = re.findall(r'[A-Za-z0-9_-]+', start.block().text())
                            if words:
                                metrics = QFontMetrics(start.charFormat().font())
                                longest = max(metrics.horizontalAdvance(word[:18]) for word in words)
                                widths[col] = max(widths[col], min(base * 10, longest + 3))
                    # Resolving collapsed borders makes Qt repaint an entire large grid
                    # on every horizontal scroll, including cells outside the viewport.
                    large_grid = child.rows() * child.columns() > 4000
                    if large_grid:
                        tf.setBorderCollapse(False)
                    tf.setCellSpacing(0.0)
                    tf.setBorder(1.0)
                    tf.setBorderBrush(border_col)
                    tf.setBorderStyle(
                        QTextFrameFormat.BorderStyle.BorderStyle_Solid)
                    tf.setTopMargin(base * 0.6)
                    tf.setBottomMargin(base * 0.6)
                    child.setFormat(tf)
                    if export_theme is None:
                        self._md_tables.append((child, widths))
                        self._size_table(child, widths)
                    else:
                        tf.setCellPadding(4)
                        child.setFormat(tf)
                    for row in range(0, 1 if large_grid else child.rows(), 2):
                        for col in range(child.columns()):
                            cell = child.cellAt(row, col)
                            cf = cell.format()
                            cf.setBackground(code_bg if row == 0 else subtle_bg)
                            cell.setFormat(cf)

        _fix_tables(doc.rootFrame())
        edit_cursor.endEditBlock()

    def _make_nav_buttons(self, layout):
        buttons = []
        for forward, label in ((False, '←'), (True, '→')):
            button = QPushButton(label)
            button.setFixedSize(26, 26)
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked, f=forward: self._navigate_md(f))
            button.hide()
            layout.addWidget(button)
            buttons.append(button)
        return buttons

    def _sync_nav_buttons(self):
        for pair in (self._nav_buttons, self._focus_nav if self._focus_dialog else ()):
            for button, stack, key, shortcut in zip(
                    pair, (self._md_back, self._md_forward),
                    ('editor.nav_back', 'editor.nav_forward'), ('Alt+Left', 'Alt+Right')):
                button.setVisible(self._md_preview_supported and bool(self._md_back or self._md_forward))
                button.setEnabled(bool(stack))
                button.setToolTip(t(key) + '  ' + QKeySequence(shortcut).toString(
                    QKeySequence.SequenceFormat.NativeText))

    @staticmethod
    def _block_key(block):
        return hashlib.blake2s(block.text().encode('utf8'), digest_size=10).hexdigest()

    def _md_location(self):
        view = self._md_browser
        cursor = view.cursorForPosition(QPoint(6, 12))
        number = cursor.blockNumber()
        index = bisect_left(view.headings, number + 1) - 1
        heading = view.headings[index] if index >= 0 else -1
        key = self._block_key(view.document().findBlockByNumber(heading)) if heading >= 0 else ''
        return (self._current_file, number, cursor.positionInBlock(),
                view.cursorRect(cursor).top(), view.horizontalScrollBar().value(),
                self.editor.verticalScrollBar().value(), heading, key, self._block_key(cursor.block()))

    def _restore_md_location(self, location):
        _, number, offset, top, x, line, heading, key, content = location
        self.editor.verticalScrollBar().setValue(line)
        self._md_follow.stop()
        self._md_adjust.stop()
        view = self._md_browser
        doc = view.document()
        doc.size()
        if key:
            matches = [n for n in view.headings if self._block_key(doc.findBlockByNumber(n)) == key]
            if matches:
                number += min(matches, key=lambda n: abs(n - heading)) - heading
        number = min(max(0, number), doc.blockCount() - 1)
        if self._block_key(doc.findBlockByNumber(number)) != content:
            for distance in range(1, min(256, doc.blockCount())):
                near = (number - distance, number + distance)
                found = next((n for n in near if 0 <= n < doc.blockCount()
                              and self._block_key(doc.findBlockByNumber(n)) == content), None)
                if found is not None:
                    number = found
                    break
        block = doc.findBlockByNumber(number)
        cursor = QTextCursor(block)
        cursor.setPosition(block.position() + min(offset, block.length() - 1))
        bar = view.verticalScrollBar()
        bar.setValue(bar.value() + view.cursorRect(cursor).top() - top)
        view.horizontalScrollBar().setValue(x)

    def _navigate_md(self, forward):
        source, dest = self._md_forward, self._md_back
        if not forward:
            source, dest = dest, source
        # Closed or removed tabs must not block the rest of the history.
        # An open buffer may still own the only copy of an unsaved document.
        while source:
            target = source[-1][0]
            if target in self._buffers or target == self._current_file or os.path.isfile(target):
                break
            source.pop()
        if not source:
            self._sync_nav_buttons()
            return
        current = self._md_location()
        path = source[-1][0]
        if not self._open_md_target(path):
            return
        dest.append(current)
        location = source.pop()
        self._md_browser.setFocus()
        self._sync_nav_buttons()
        self._restore_md_location(location)

    def _visit_md(self, path, fragment):
        current = self._md_location()
        if self._open_md_target(path, fragment) and current != self._md_location():
            self._md_browser.setFocus()
            self._md_back.append(current)
            del self._md_back[:-80]
            self._md_forward.clear()
            self._sync_nav_buttons()

    def _link_preview(self, url):
        if url.scheme() in ('https', 'http'):
            return url.toDisplayString()
        if (not self._current_file or not url.isValid() or url.scheme() or url.authority()
                or self._current_file in self._remote_locations or self._current_file in self._remote_sync_states
                or url.path().startswith(('/', chr(92))) or ':' in url.path() or chr(0) in url.path()):
            return ''
        target = (os.path.abspath(os.path.join(os.path.dirname(self._current_file), url.path()))
                  if url.path() else self._current_file)
        exists = os.path.isfile(target)
        if not exists and target not in self._buffers and target != self._current_file:
            return t('editor.file_not_found', path=target)
        title = url.fragment()
        if Path(target).suffix.lower() in ('.md', '.markdown'):
            if target == self._current_file:
                lines = self._md_snapshot
            elif target in self._buffers:
                lines = self._buffers[target].document.toPlainText().splitlines()
            else:
                try:
                    with open(target, 'rb') as stream:
                        lines = stream.read(65536).decode('utf8', 'replace').splitlines()
                except OSError:
                    lines = []
            for _, _, text in source_headings(lines):
                if not title or self._md_github_slug(text) == title.lower():
                    title = text
                    break
        return (title + '\n' if title else '') + (target if exists else t('editor.file_not_found', path=target))

    def _on_md_link_clicked(self, url: QUrl):
        """Keep local Markdown navigation in the same pane and its existing buffers."""
        if url.scheme() == 'missing-image' and url.toString() in self._missing_images:
            self._relink_image(*self._missing_images[url.toString()])
            return
        if url.scheme() in ('http', 'https'):
            QDesktopServices.openUrl(url)
            return
        if not url.isValid() or url.scheme() or url.authority():
            return
        path = url.path()
        if not path:
            if url.hasFragment():
                self._visit_md(self._current_file, url.fragment())
            return
        if (not self._current_file or self._current_file in self._remote_locations
                or self._current_file in self._remote_sync_states
                or path.startswith(('/', '\\')) or ':' in path or '\x00' in path
                or Path(path).suffix.lower() not in ('.md', '.markdown')):
            return
        target = os.path.abspath(os.path.join(os.path.dirname(self._current_file), path))
        if Path(os.path.realpath(target)).suffix.lower() not in ('.md', '.markdown'):
            return
        self._visit_md(target, url.fragment())

    def _open_md_target(self, path, fragment=''):
        split = self._md_split
        focus = self._focus_dialog is not None
        if focus:
            previous_mode = self._previous_mode
            split = previous_mode == 'split'
        if path != self._current_file:
            if not self.open_file(path):
                return False
            if split:
                self._set_live_preview(True)
            elif not self._in_md_preview:
                self._set_md_preview(True, sync_scroll=False)
            if focus:
                self._focus_reading()
                self._previous_mode = previous_mode
        elif not self._in_md_preview:
            self._set_md_preview(True, sync_scroll=False)
        self._md_follow.stop()
        self._md_follow_pending = False
        self._md_adjust.stop()
        if fragment:
            self._md_scroll_to_heading(fragment)
        else:
            self._md_browser.verticalScrollBar().setValue(0)
        return True

    @staticmethod
    def _md_github_slug(text: str) -> str:
        """GitHub 风格的标题锚点 slug：小写、去标点（保留字母数字/CJK/
        连字符/下划线）、每个空格换成一个连字符。"""
        t = text.strip().lower()
        t = re.sub(r'[^\w\- ]', '', t)
        return t.replace(' ', '-')

    def _md_scroll_to_heading(self, fragment: str):
        """滚动预览到 slug 匹配的标题；找不到则原地不动。"""
        want = fragment.strip().lower()
        if not want:
            return
        doc = self._md_browser.document()
        doc.size()   # 惰性布局：先完成整篇布局，blockBoundingRect 才可靠
        fallback = None
        for slug, number in self._heading_slugs(doc):
            if slug == want:
                self._jump_heading(number)
                return True
            if fallback is None and re.sub('-+', '-', slug) == re.sub('-+', '-', want):
                fallback = number
        if fallback is not None:
            self._jump_heading(fallback)
            return True
        return False

    @classmethod
    def _unique_slugs(cls, titles):
        used = set()
        counts = {}
        for title in titles:
            base = cls._md_github_slug(title)
            n = counts.get(base, 0)
            slug = base if not n else f'{base}-{n}'
            while slug in used:
                n += 1
                slug = f'{base}-{n}'
            used.add(slug)
            counts[base] = n + 1
            yield slug

    @classmethod
    def _heading_slugs(cls, doc):
        headings = {}
        block = doc.begin()
        while block.isValid():
            if block.blockFormat().headingLevel():
                headings[block.blockNumber()] = block.text()
            block = block.next()
        return zip(cls._unique_slugs(headings.values()), headings)

    def _link_issues(self):
        return self._scan_links(*self._link_snapshot())

    def _link_snapshot(self):
        return (self.editor.toPlainText(), os.path.abspath(self._current_file),
                {os.path.abspath(path): buf.document.toPlainText() for path, buf in self._buffers.items()
                 if Path(path).suffix.lower() in ('.md', '.markdown')})

    @classmethod
    def _scan_links(cls, source, current, buffers, cancelled=None):
        cache = {}

        def anchors(path):
            if path not in cache:
                if path == current:
                    text = source
                elif path in buffers:
                    text = buffers[path]
                else:
                    with open(path, 'rb') as stream:
                        data = stream.read(8 * 1024 * 1024 + 1)
                    if len(data) > 8 * 1024 * 1024:
                        raise OSError(path)
                    text = data.decode('utf-8-sig')
                doc = QTextDocument()
                doc.setLayoutEnabled(False)
                doc.setMarkdown(text, QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                                | QTextDocument.MarkdownFeature.MarkdownNoHTML)
                cache[path] = {re.sub('-+', '-', slug) for slug, _ in cls._heading_slugs(doc)}
            return cache[path]

        for link in markdown_source.links(source.split('\n'), unresolved=True, cancelled=cancelled):
            if cancelled and cancelled():
                return
            name = link.destination.name
            if link.reference and link.destination.line == link.line and link.destination.start == link.start:
                yield link.line, t('editor.undefined_ref'), name
                continue
            url = QUrl(name)
            if url.authority() or (url.scheme() and not url.isLocalFile()):
                continue
            if link.image:
                if not markdown_assets.local_paths(current, name):
                    continue
                path = markdown_assets.image_path(current, name)
                if not path or not QImageReader(path).size().isValid():
                    yield link.line, t('editor.missing_image'), name
                continue
            part = url.toLocalFile() if url.isLocalFile() else url.path()
            if part.startswith(('//', '\\\\')) or '\x00' in part:
                continue
            target = os.path.abspath(os.path.join(os.path.dirname(current), part)) if part else current
            if target != current and not os.path.exists(target):
                yield link.line, t('editor.broken_link'), name
            elif url.fragment() and Path(target).suffix.lower() in ('.md', '.markdown'):
                try:
                    if re.sub('-+', '-', url.fragment().strip().lower()) not in anchors(target):
                        yield link.line, t('editor.bad_anchor'), name
                except (OSError, UnicodeError):
                    yield link.line, t('editor.unchecked'), name

    def _check_links(self):
        from queue import Empty, SimpleQueue
        from threading import Event
        from PyQt6.QtCore import QThreadPool
        from PyQt6.QtWidgets import QListWidget

        dialog = QDialog(self._focus_dialog or self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(t('editor.check_links'))
        layout = QVBoxLayout(dialog)
        items = QListWidget()
        layout.addWidget(items)
        status = QLabel(t('editor.checking_links'))
        layout.addWidget(status)
        close = QPushButton(t('paste.btn_cancel'))
        close.setAutoDefault(False)
        close.clicked.connect(dialog.reject)
        layout.addWidget(close)
        snapshot = self._link_snapshot()
        revision = self.editor.document().revision()
        cancelled = Event()
        results = SimpleQueue()
        timer = QTimer(dialog)
        dialog.finished.connect(lambda: cancelled.set())
        dialog.destroyed.connect(lambda: cancelled.set())

        def scan():
            # Only immutable source snapshots cross the GUI thread boundary.
            try:
                for issue in FileEditorWidget._scan_links(*snapshot, cancelled.is_set):
                    results.put(issue)
            except Exception as exc:
                results.put((None, t('editor.read_error', error=str(exc)), ''))
            finally:
                results.put(None)

        def drain():
            for _ in range(250):
                try:
                    issue = results.get_nowait()
                except Empty:
                    break
                if issue is None:
                    timer.stop()
                    close.setText(t('common.close'))
                    status.setVisible(not items.count())
                    status.setText(t('editor.links_ok'))
                    break
                line, kind, name = issue
                items.addItem(f'{line + 1}   {kind}   {name}' if line is not None else kind)
                items.item(items.count() - 1).setData(Qt.ItemDataRole.UserRole, line)

        def jump(item):
            line = item.data(Qt.ItemDataRole.UserRole)
            if line is None or cancelled.is_set():
                return
            dialog.accept()
            if (not self._current_file or os.path.abspath(self._current_file) != snapshot[1]
                    or revision != self.editor.document().revision()):
                return
            if self._focus_dialog:
                self._focus_dialog.reject()
            self.goto_line(line + 1)

        items.itemClicked.connect(jump)
        items.itemActivated.connect(jump)
        dialog.resize(540, 340)
        dialog.open()
        timer.timeout.connect(drain)
        timer.start(20)
        QThreadPool.globalInstance().start(scan)

    @staticmethod
    def _cell_text(cell):
        cursor = cell.firstCursorPosition()
        cursor.setPosition(cell.lastCursorPosition().position(), QTextCursor.MoveMode.KeepAnchor)
        return cursor.selectedText().replace('\u2029', ' ').replace('\u2028', ' ').replace('\t', ' ')

    def _asset_review(self):
        path = self._current_file

        def scan():
            if path != self._current_file:
                raise OSError(str(path))
            buffers = []
            for pane in QApplication.allWidgets():
                if not isinstance(pane, FileEditorWidget):
                    continue
                if pane._current_file and pane._md_preview_supported:
                    buffers.append((pane._current_file, pane.editor.toPlainText()))
                buffers.extend((name, buf.document.toPlainText()) for name, buf in pane._buffers.items()
                               if buf.dirty and Path(name).suffix.lower() in ('.md', '.markdown'))
            return markdown_assets.review(path, self.editor.toPlainText(), buffers, _IMAGE_EXTENSIONS)

        dialog = markdown_assets.AssetReview(self._focus_dialog or self, scan)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()

    def _export_actions(self, menu):
        for suffix in ('html', 'pdf'):
            menu.addAction(t('editor.export_' + suffix), partial(self._export_markdown, suffix))

    def _export_markdown(self, suffix):
        import markdown_export
        parent = self._focus_dialog or self
        filename = Path(self._current_file).with_suffix('.' + suffix)
        path, _ = QFileDialog.getSaveFileName(parent, t('editor.export_' + suffix),
                                              str(filename), f'{suffix.upper()} (*.{suffix})')
        if not path:
            return
        error = None
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            markdown_export.save(self, path, suffix == 'pdf')
        except (OSError, ValueError) as exc:
            error = str(exc)
        finally:
            QApplication.restoreOverrideCursor()
        if error:
            QMessageBox.warning(parent, t('editor.export_failed'), error)

    def _source_fold_actions(self, menu, line):
        if line is not None:
            menu.addAction(t('editor.fold_section'), lambda: self.editor.fold_source(line))
        menu.addAction(t('editor.fold_all'), lambda: self.editor.fold_source())
        menu.addAction(t('editor.unfold_all'), lambda: self.editor.fold_source(collapse=False))

    def _source_actions(self, menu, cursor):
        editor = self.editor
        self._export_actions(menu)
        if self._reading_key():
            menu.addAction(t('editor.check_links'), self._check_links)
            menu.addAction(t('editor.assets'), self._asset_review)
        mime = QApplication.clipboard().mimeData()
        if mime and mime.hasText():
            text = mime.text()
            menu.addAction(t('editor.paste_plain'), partial(markdown_editing.paste_plain, editor, text))
            if markdown_editing.paste_table(editor, text, probe=True):
                menu.addAction(t('editor.paste_table'), partial(markdown_editing.paste_table, editor, text))
                menu.addAction(t('editor.literal_table'),
                               partial(markdown_editing.paste_table, editor, text, literal=True))
        if cursor.block().previous().userState() > 0 or cursor.block().userState() > 0:
            return
        block = cursor.block()
        if next(source_headings([block.text(), block.next().text()]), (None,))[0] == 0:
            self._source_fold_actions(menu, block.blockNumber())
        elif editor._source_folds:
            menu.addAction(t('editor.unfold_all'), lambda: editor.fold_source(collapse=False))
        active = editor.textCursor()
        if not active.hasSelection():
            active = cursor
        revision = editor.document().revision()
        for op, change in markdown_editing.list_changes(editor, active).items():
            key = 'dirhistory.move_' + op if op in ('up', 'down') else 'editor.' + op
            menu.addAction(t(key), partial(markdown_editing.apply_list_change, editor, change, revision))
        if re.match(r'^(?:[ \t]*>[ \t]?)*[ \t]*\d{1,9}[.)]\s', cursor.block().text()):
            def renumber():
                if not editor.textCursor().hasSelection():
                    cursor.clearSelection()
                    editor.setTextCursor(cursor)
                markdown_editing.renumber(editor)
            menu.addAction(t('editor.renumber'), renumber)
        if '|' in cursor.block().text():
            for first, rows in markdown_editing.source_tables(editor):
                row = cursor.blockNumber() - first
                if 0 <= row < len(rows):
                    before = QTextCursor(cursor)
                    before.movePosition(QTextCursor.MoveOperation.StartOfBlock, QTextCursor.MoveMode.KeepAnchor)
                    prefix = before.selectedText()
                    col = len(markdown_source.cells(prefix + 'x')) - 1
                    self._table_edit_menu(menu, first, rows, row, min(len(rows[0]) - 1, max(0, col)))
                    return
        def insert():
            if editor.isReadOnly():
                return
            insertion = QTextCursor(cursor)
            insertion.movePosition(QTextCursor.MoveOperation.EndOfBlock)
            prefix = '\n\n' if insertion.block().text() else ''
            insertion.insertText(prefix + '|   |   |\n| --- | --- |\n|   |   |\n')
            insertion.movePosition(QTextCursor.MoveOperation.PreviousBlock, QTextCursor.MoveMode.MoveAnchor, 3)
            insertion.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.MoveAnchor, 2)
            editor.setTextCursor(insertion)
        menu.addAction(t('editor.insert_table'), insert)

    def _table_edit_menu(self, menu, first, rows, row, col):
        revision = self.editor.document().revision()
        sub = menu.addMenu(t('editor.edit_table'))
        def edit(operation):
            if self.editor.document().revision() != revision:
                return
            new = markdown_source.format_table(rows, operation, row, col)
            focus = max(row + 1, 2) if operation == 'insert_row' else row
            focus += {'row_up': -1, 'row_down': 1}.get(operation, 0)
            focus = min(focus, len(new) - 1)
            markdown_editing.replace_lines(self.editor, first, first + len(rows), new, first + focus)
        for key in ('insert_row', 'insert_col', 'align_left', 'align_center', 'align_right', 'format_table'):
            sub.addAction(t('editor.' + key), partial(edit, key))

        for key, allowed in [('row_up', row > 2), ('row_down', 2 <= row < len(rows) - 1),
                             ('col_left', col > 0), ('col_right', col + 1 < len(rows[0])),
                             ('delete_row', row >= 2), ('delete_col', len(rows[0]) > 1)]:
            sub.addAction(t('editor.' + key), partial(edit, key)).setEnabled(allowed)

    def _table_actions(self, menu, cursor):
        table = cursor.currentTable()
        if table is None:
            return
        cell = table.cellAt(cursor)
        if not cell.isValid():
            return

        def copy_table():
            rows = ('\t'.join(self._cell_text(table.cellAt(r, c)) for c in range(table.columns()))
                    for r in range(table.rows()))
            QApplication.clipboard().setText('\n'.join(rows))

        if not self.editor.isReadOnly() and not self._md_live.isActive():
            tables = list(markdown_source.tables(self._md_snapshot))
            if len(tables) == len(self._md_tables):
                for (first, rows), (rendered, _) in zip(tables, self._md_tables):
                    if rendered == table and table.rows() + 1 == len(rows) and table.columns() == len(rows[0]):
                        self._table_edit_menu(menu, first, rows, cell.row() + int(cell.row() > 0), cell.column())
                        break
        menu.addSeparator()
        menu.addAction(t('editor.copy_cell'), lambda: QApplication.clipboard().setText(self._cell_text(cell)))
        menu.addAction(t('editor.copy_table'), copy_table)

    def _show_md_context_menu(self, pos):
        """预览页右键菜单：Qt 标准项（复制/全选）+ 源码页同款窗格级动作。

        动作追加复用 CodeEditor.append_pane_actions——分屏/移动信号仍从
        源码编辑器冒泡到本窗格，与源码页路径一致。
        """
        menu = self._md_browser.createStandardContextMenu(pos)
        if self._md_browser.headings:
            menu.addSeparator()
            menu.addAction(t('editor.fold_all'), lambda: self._md_browser.fold_sections(True))
            menu.addAction(t('editor.unfold_all'), lambda: self._md_browser.fold_sections(False))
        self._export_actions(menu)
        if self._reading_key():
            menu.addAction(t('editor.check_links'), self._check_links)
            menu.addAction(t('editor.assets'), self._asset_review)
        self._table_actions(menu, self._md_browser.cursorForPosition(pos))
        name = self._md_browser.image_at(pos)
        path = self._md_image_path(name)
        if path and QImageReader(path).canRead():
            menu.addSeparator()
            menu.addAction(t('editor.view_image'), lambda: self._view_md_image(name))
            self._md_image_actions(menu, path)
            self._image_width_actions(menu, pos, name)
            menu.addSeparator()
        block = self._md_browser.cursorForPosition(pos).blockNumber()
        menu.addAction(t('editor.locate'), lambda: self._locate_source(block))
        if not self._focus_dialog:
            self.editor.append_pane_actions(menu)
        menu.exec(self._md_browser.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def goto_line(self, line_no: int):
        """把光标移动到第 line_no 行（1 基）并滚动到可见处。
        用于从内容搜索结果跳转。图片模式或无效行号时静默忽略。"""
        if self._in_image_mode or line_no is None or line_no < 1:
            return
        # 预览模式下先切回源码，行号跳转才可见
        if self._in_md_preview and not self._md_split:
            self._set_md_preview(False, sync_scroll=False)
        doc = self.editor.document()
        block = doc.findBlockByNumber(line_no - 1)
        if not block.isValid():
            # 行号超出范围（文件可能已变化）→ 退到末行
            block = doc.lastBlock()
        cur = QTextCursor(block)
        self.editor.setTextCursor(cur)
        self.editor.centerCursor()
        self.editor.setFocus()

    def _open_image_file(self, file_path: str) -> bool:
        """把图片读进 QPixmap 并显示在图片预览页"""
        reader = QImageReader(file_path)
        reader.setAutoTransform(True)  # 应用 EXIF 旋转
        image = reader.read()
        if image.isNull():
            QMessageBox.warning(
                self, t("editor.error"),
                t("editor.read_error", error=reader.errorString() or "decode failed")
            )
            return False

        self._loading = True
        try:
            self._switch_document()
        finally:
            self._loading = False

        if any(buffer.backup_pending for buffer in self._buffers.values()):
            self._autosave_timer.start()
        else:
            self._autosave_timer.stop()
        self._last_autosave_hash = None

        # 关闭可能正在显示文本搜索栏
        if hasattr(self, 'search_bar') and not self.search_bar.isHidden():
            self.search_bar.close_search()

        # 清掉文本编辑器内容，避免再次切回文本时还残留上一个图片之前的文本
        if self._highlighter is not None:
            self._highlighter.setDocument(None)
            self._highlighter.deleteLater()
            self._highlighter = None
        self.editor.blockSignals(True)
        self.editor.clear()
        self.editor.blockSignals(False)

        self._current_file = file_path
        self._file_encoding = "utf-8"
        self._original_content = ""  # 图片不参与文本 modified 判定
        self._set_md_support(False)
        self._image_pixmap = QPixmap.fromImage(image)
        self._in_image_mode = True
        self._stack.setCurrentIndex(1)
        self._apply_image_to_label()
        self._update_title()
        # 图片模式也跟踪：被外部覆盖时可以重新加载
        self._start_watching(file_path)
        # 图片同样进窗格内标签（只读，无脏状态）
        self._sync_tab_for_current_file()
        return True

    def _apply_image_to_label(self):
        """把 self._image_pixmap 按视口尺寸等比缩放展示（不放大原图）"""
        if self._image_pixmap is None or self._image_pixmap.isNull():
            self._image_label.clear()
            return
        viewport = self._image_scroll.viewport()
        vw = max(1, viewport.width())
        vh = max(1, viewport.height())
        pw = self._image_pixmap.width()
        ph = self._image_pixmap.height()
        # 不放大；只有图片大于视口时才缩小到视口大小内
        if pw <= vw and ph <= vh:
            scaled = self._image_pixmap
        else:
            scaled = self._image_pixmap.scaled(
                vw, vh,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        self._image_label.setPixmap(scaled)
        self._image_label.resize(scaled.size())

    def _show_image_context_menu(self, pos):
        """图片预览的右键菜单：复制到剪贴板 / 另存为"""
        if not self._in_image_mode or self._image_pixmap is None or self._image_pixmap.isNull():
            return
        menu = QMenu(self)
        bg_medium = self.theme.get('bg_medium', '#2d2d44')
        text = self.theme.get('text', '#eaeaea')
        accent = self.theme.get('accent', '#667eea')
        border = self.theme.get('border', '#3d3d5c')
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
            }}
        """)
        copy_act = menu.addAction(t("editor.copy_image"))
        save_act = menu.addAction(t("editor.save_image_as"))
        menu.addSeparator()
        close_act = menu.addAction(t("editor.close_image"))

        chosen = menu.exec(QCursor.pos())
        if chosen is copy_act:
            self._copy_image_to_clipboard()
        elif chosen is save_act:
            self._save_image_as()
        elif chosen is close_act:
            self._close_editor()

    def _copy_image_to_clipboard(self):
        """把原图（不是缩放后的）放到系统剪贴板"""
        if self._image_pixmap is None or self._image_pixmap.isNull():
            return
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return
        # setPixmap 在 macOS / Windows / Linux 上都会同时写 image MIME 数据，
        # 这样粘贴到 Slack/微信/编辑器等都能直接得到一张图片。
        clipboard.setPixmap(self._image_pixmap)

    def _save_image_as(self):
        """把原图另存到本地（默认文件名取自当前文件）"""
        if self._image_pixmap is None or self._image_pixmap.isNull():
            return
        default_name = os.path.basename(self._current_file or "image.png")
        path, _ = QFileDialog.getSaveFileName(
            self, t("editor.save_image_as"), default_name,
            "Images (*.png *.jpg *.jpeg *.bmp *.webp);;All Files (*)"
        )
        if not path:
            return
        # QPixmap.save 根据扩展名自动选格式；失败时弹错误
        if not self._image_pixmap.save(path):
            QMessageBox.warning(
                self, t("editor.error"),
                t("editor.save_image_failed", path=path)
            )

    def _setup_highlighter(self, file_path: str):
        """根据文件类型设置语法高亮"""
        ext = Path(file_path).suffix.lower()
        name = Path(file_path).name.lower()

        # 移除旧的高亮器
        if self._highlighter:
            self._highlighter.setDocument(None)
            self._highlighter.deleteLater()
            self._highlighter = None

        if ext == '.py':
            factory = _python_rules
        elif ext in ('.md', '.markdown'):
            self._highlighter = MarkdownHighlighter(self.editor, self.theme)
            return
        elif ext in ('.sh', '.bash', '.zsh', '.ksh', '.fish') or \
                name in ('.bashrc', '.bash_profile', '.zshrc', '.profile', '.zprofile'):
            factory = _shell_rules
        elif ext == '.json':
            factory = _json_rules
        elif ext in ('.yml', '.yaml'):
            factory = _yaml_rules
        elif ext in ('.js', '.jsx', '.mjs', '.cjs'):
            factory = partial(_js_ts_rules, is_ts=False)
        elif ext in ('.ts', '.tsx'):
            factory = partial(_js_ts_rules, is_ts=True)
        elif name == 'dockerfile' or name.startswith('dockerfile.') or ext == '.dockerfile':
            factory = _dockerfile_rules
        elif name in ('makefile', 'gnumakefile', 'bsdmakefile') or \
                name.startswith('makefile.') or ext in ('.mk', '.make'):
            factory = _makefile_rules
        elif ext in ('.toml', '.ini', '.conf', '.cfg', '.properties'):
            factory = _ini_rules
        else:
            return
        self._highlighter = SourceHighlighter(self.editor, factory, self.theme)

    def _atomic_write_bytes(self, path: str, data: bytes):
        """保存到真实目标，保留权限；失败时保留旧文件和编辑缓冲区。"""
        with atomic_writer(path, binary=True, preserve_mode=True,
                           follow_symlinks=True) as stream:
            stream.write(data)

    def _paste_markdown_images(self, source):
        """Persist assets before inserting one undoable relative Markdown edit."""
        if not self._current_file or self.editor.isReadOnly():
            return
        assets = Path(os.path.abspath(self._current_file)).parent / 'assets'
        created = []
        links = []
        try:
            assets.mkdir(exist_ok=True)
            files = CodeEditor._markdown_image_files(source)
            def store_image(digest, suffix, original=None, data=None):
                destination = assets / f'image_{digest}{suffix}'
                if os.path.lexists(destination):
                    if (not destination.is_symlink() and destination.is_file()
                            and file_sha256(destination) == digest):
                        links.append(f'![image](assets/{destination.name})')
                        return
                    destination = assets / f'image_{uuid.uuid4().hex}{suffix}'
                with atomic_writer(destination, binary=True) as dst:
                    if original:
                        with open(original, 'rb') as src:
                            shutil.copyfileobj(src, dst)
                    else:
                        dst.write(data)
                created.append(destination)
                links.append(f'![image](assets/{destination.name})')

            if files:
                for original in files:
                    store_image(file_sha256(original), Path(original).suffix.lower(), original=original)
            else:
                data = source.imageData()
                image = data.toImage() if isinstance(data, QPixmap) else QImage(data)
                if image.isNull():
                    raise ValueError(t('editor.clipboard_image_invalid'))
                buffer = QBuffer()
                if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(buffer, 'PNG'):
                    raise OSError(t('editor.clipboard_image_invalid'))
                raw = bytes(buffer.data())
                store_image(hashlib.sha256(raw).hexdigest(), '.png', data=raw)
            self.editor.insertPlainText('\n'.join(links) + '\n')
        except Exception as exc:
            # A failed multi-image paste must not leave a partial text edit or
            # orphan assets from the successfully copied portion of the batch.
            for destination in created:
                try:
                    destination.unlink()
                except OSError:
                    logger.warning('Could not remove failed paste asset %s', destination,
                                   exc_info=True)
            QMessageBox.warning(self, t('editor.paste_image'),
                                t('editor.paste_image_failed', error=str(exc)))

    def _write_document(self, path, content, encoding, eol, baseline, silent):
        # 兜底红线：自动保存绝不把非空文件清空。
        # 「缓冲区空、磁盘非空」几乎总是程序状态错乱（装载中途、窗格复用、
        # 控件已析构等），而不是用户意图；真要清空文件，手动 Cmd+S 仍然可以。
        # 这条与 _loading 守卫互为冗余——数据丢失不可逆，宁可多一道。
        if silent and not content:
            try:
                if (os.path.isfile(path)
                        and os.path.getsize(path) > 0):
                    logger.warning(
                        "auto-save refused: buffer empty but %s is not",
                        path)
                    return None
            except OSError:
                logger.debug("auto-save empty check failed", exc_info=True)

        # 比对读取时的字节基线：时间戳可能被同步/恢复工具保留或回退。
        # 读取失败向外抛出，不能在无法确认磁盘状态时覆盖文件。
        if baseline is not None and os.path.isfile(path):
            disk_hash = file_sha256(path)
            if disk_hash != baseline:
                if silent:
                    logger.debug("auto-save skipped (disk changed): %s",
                                 path)
                    return None
                reply = QMessageBox.question(
                    self, t("editor.save_conflict_title"),
                    t("editor.save_conflict_msg",
                      name=os.path.basename(path)),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return None

        # 用打开时检测到的编码写回（utf-8-sig 自动带 BOM）；新建文件默认 utf-8
        # 缓冲区恒为 LF；按打开时记下的行尾写回（CRLF 文件保持 CRLF）
        out_text = content if eol == '\n' else content.replace('\n', eol)
        try:
            data = out_text.encode(encoding)
        except (UnicodeEncodeError, LookupError):
            # 新输入的字符旧编码放不下（如往 latin-1 文件里打中文）→ 升级 utf-8
            encoding = 'utf-8'
            data = out_text.encode(encoding)
        # 记下我们写下的字节指纹：watcher 据此识别"这是我自己的保存"，而不是
        # 用一个 1.5s 时间窗盲目吞掉这期间的所有事件（那会漏掉真实的外部改动）。
        # 原子写：避免写一半崩溃截断原文件（见 _atomic_write_bytes）
        self._atomic_write_bytes(path, data)
        return data, encoding

    def _save_background_documents(self):
        saved = 0
        for path, buffer in list(self._buffers.items()):
            if not buffer.dirty:
                continue
            content = buffer.document.toPlainText()
            try:
                written = self._write_document(path, content, buffer.encoding, buffer.eol,
                                               buffer.disk_hash, silent=True)
            except OSError:
                logger.debug('background save failed for %s', path, exc_info=True)
                continue
            if written is None:
                continue
            data, buffer.encoding = written
            buffer.original = content
            buffer.disk_hash = hashlib.sha256(data).hexdigest()
            buffer.dirty = False
            buffer.backup_hash = None
            buffer.backup_pending = False
            self._remove_autosave_backup(path)
            self._refresh_file_tab(self._tab_paths().index(path))
            self.file_saved.emit(path)
            self.remote_save_requested.emit(path, data)
            saved += 1
        return saved

    def save_file(self, silent: bool = False) -> bool:
        """保存文件。

        silent=True（自动保存用）：任何需要提问/报错的分支一律放弃保存并
        返回 False，绝不弹对话框——自动保存发生在用户切走的瞬间，突然拦一个
        模态框比不保存更糟。文件保持脏状态，标题栏 ● 仍在，用户手动保存时
        会看到真正的冲突提示或错误原因。
        """
        if not self._current_file:
            if silent:
                return False   # 未命名文件：save_file_as 会弹文件选择框
            return self.save_file_as()

        try:
            content = self.editor.toPlainText()

            baseline = self._disk_content_hash if self._disk_content_path == self._current_file else None
            written = self._write_document(self._current_file, content, self._file_encoding,
                                           self._file_eol, baseline, silent)
            if written is None:
                return False
            data, self._file_encoding = written
            self._last_saved_hash = hashlib.sha1(data).hexdigest()
            self._disk_content_hash = hashlib.sha256(data).hexdigest()
            self._disk_content_path = self._current_file
            # 更新原始内容，这样 is_modified() 会返回 False
            self._original_content = content
            self._mark_baseline()
            self._file_missing = False
            # 保存成功 → 崩溃恢复备份已无意义，删掉
            self._remove_autosave_backup()
            self._refresh_known_mtime()
            self._update_title()
            saved_path = self._current_file
            self.file_saved.emit(saved_path)
            self.remote_save_requested.emit(saved_path, data)
            return True
        except Exception as e:
            if silent:
                logger.debug("auto-save failed: %s", e, exc_info=True)
                return False
            QMessageBox.warning(self, t("editor.save_failed_title"), t("editor.save_failed_msg", error=e))
            return False

    def auto_save_if_dirty(self) -> bool:
        """自动保存（失焦触发）：有改动就静默落盘，任何异常情况都留脏不打扰。

        远程文件同样适用——保存会照常发出 file_saved，由主窗口转成 SFTP 上传。
        """
        if not self._current_file or self._in_image_mode or not self.is_modified():
            return False
        if getattr(self, '_loading', False):
            # 正在装载文件：缓冲区还没填好，此刻保存会把空/旧内容写进新文件
            return False
        return self.save_file(silent=True)

    def save_file_as(self) -> bool:
        """另存为"""
        from PyQt6.QtWidgets import QFileDialog

        file_path, _ = QFileDialog.getSaveFileName(
            self, t("editor.save_as_title"),
            self._current_file or "",
            t("editor.all_files")
        )

        if not file_path:
            return False

        old_path = self._current_file
        destination = self._buffers.get(file_path)
        if destination and destination.dirty:
            QMessageBox.warning(self, t("editor.save_as_title"), t("editor.target_open"))
            return False
        self._current_file = file_path
        ok = self.save_file()
        if not ok:
            self._current_file = old_path
            return False
        if file_path != old_path and file_path in self._tab_paths():
            self._remove_tab_by_path(file_path)
        if old_path == self._preview_path:
            self._preview_path = None
        # 另存为改变了路径：把当前标签改指新路径（标题/tooltip 一并更新）
        paths = self._tab_paths()
        if old_path in paths:
            idx = paths.index(old_path)
            self.tab_bar.setTabData(idx, file_path)
            self.tab_bar.setTabText(idx, os.path.basename(file_path))
            self.tab_bar.setTabToolTip(idx, file_path)
        else:
            self._sync_tab_for_current_file()
        if old_path and old_path != file_path:
            self._remove_autosave_backup(old_path)
            self._release_remote_tab(old_path)
        self._start_watching(file_path)
        self._refresh_tab_strip_visibility()
        return True

    def _on_text_changed(self):
        """文本变化时更新标题"""
        if not self._loading and self.is_modified() and self._current_file == self._preview_path:
            self._preview_path = None
            self._refresh_tab_strip_visibility()
        self._update_title()
        # 分屏编辑停顿后统一刷新，避免每个按键都重排整篇文档。
        # open_file 装载中的 setPlainText 不算：那时是否进预览还没决定，
        # 由 open_file 装载完成后统一处理（避免同一次打开渲染多遍）。
        if not self._in_md_preview and not self.outline.isHidden() and not self._loading:
            self._outline_refresh.start(220)
        if self._in_md_preview and not self._loading:
            if self._md_split:
                big = self.editor.document().characterCount() > _MD_AUTO_PREVIEW_MAX_BYTES
                # When a full render is slow, wait for a longer typing pause.
                delay = max(1200 if big else 250, 3 * self._md_render_ms)
                if (not self._md_last_full_edit
                        and self.editor.document().blockCount() == len(self._md_snapshot)):
                    delay = 250
                self._md_live.start(min(4000, delay))
            else:
                self._render_md_preview()

    def _update_title(self):
        """更新标题"""
        if self._current_file:
            file_name = os.path.basename(self._current_file)
            enc = (self._file_encoding or 'utf-8').lower()
            parts = [file_name]
            tips = []
            if not self._in_image_mode and enc != 'utf-8':
                # 非 utf-8 编码：标题后缀 + tooltip 提示保存时按此编码写回
                parts.append(enc.upper())
                tips.append(t("editor.encoding_tooltip", encoding=enc.upper()))
            if not self._in_image_mode and self._file_eol == '\r\n':
                # CRLF 文件：与编码同款提示，保存时按 CRLF 写回
                parts.append('CRLF')
                tips.append('CRLF')
            if self._file_missing:
                # 文件树里已被删除：标记而不弹窗，缓冲区保留，下次保存重建
                parts[0] = f"{file_name} ⚠"
                tips.append(t("editor.file_deleted_msg", name=file_name))
            location = self._remote_locations.get(self._current_file)
            if location:
                identity = t('remote.editing_remote', host=location[0], path=location[1])
                parts.append(identity)
                tips.append(identity)
            self.file_label.setText("  ·  ".join(parts))
            self.file_label.setToolTip("\n".join(tips))
            # 通过比较内容判断是否修改
            self.modified_label.setText("●" if self.is_modified() else "")
        else:
            self.file_label.setText(t("editor.no_file"))
            self.file_label.setToolTip("")
            self.modified_label.setText("")

        index = self.tab_bar.currentIndex()
        if index >= 0 and not self._loading and self.tab_bar.tabData(index) == self._current_file:
            self._refresh_file_tab(index)
        self._update_remote_sync_ui()

    def set_remote_location(self, path, host, remote_path):
        self._remote_locations[path] = (host, remote_path)
        if path == self._current_file:
            self._update_title()

    def set_remote_sync_state(self, path, state, error=''):
        if path != self._current_file and path not in self._tab_paths():
            return
        self._remote_sync_states[path] = (state, error)
        self._update_remote_sync_ui()

    def _update_remote_sync_ui(self):
        status = self._remote_sync_states.get(self._current_file)
        self.sync_label.setVisible(status is not None)
        self.sync_retry_btn.setVisible(status is not None and status[0] in ('failed', 'conflict'))
        self.sync_retry_btn.setText(t('remote.sync_compare' if status and status[0] == 'conflict' else 'remote.sync_retry'))
        if status:
            state, error = status
            self.sync_label.setText(t('remote.sync_conflict_status' if state == 'conflict' else 'remote.sync_' + state))
            self.sync_label.setToolTip(error)

    def _retry_remote_sync(self):
        if self._current_file:
            status = self._remote_sync_states.get(self._current_file)
            if status and status[0] == 'conflict':
                self.remote_sync_compare.emit(self._current_file)
                return
            if self.is_modified():
                self.save_file()  # Saving also queues the newest version for upload.
            else:
                self.remote_sync_retry.emit(self._current_file)

    def show_remote_comparison(self, path, remote_data):
        if path != self._current_file:
            return
        from remote_conflict_dialog import merge_remote_contents
        remote_missing = remote_data is None
        remote_text, _ = _decode_with_fallback(remote_data or b'')
        merged = merge_remote_contents(self, self.editor.toPlainText(), remote_text,
                                       remote_missing=remote_missing)
        if merged is not None and path == self._current_file:
            self.editor.setPlainText(merged)
            self.remote_sync_resolved.emit(
                path, REMOTE_MISSING if remote_missing else hashlib.sha256(remote_data).hexdigest())
            self.save_file()

    def _mark_baseline(self, dirty: bool = False):
        """装载/保存后把当前 document revision 记为"干净"基准。

        dirty=True（恢复了崩溃备份）：内容与磁盘不同，基准留在 -1 让
        is_modified 走内容比较（结果必然为 True）。
        """
        doc = self.editor.document()
        self._baseline_revision = -1 if dirty else doc.revision()
        self._baseline_length = utf16_length(self._original_content) if dirty else doc.characterCount() - 1
        self._mod_cache = (-1, False)
        doc.setModified(dirty)

    def is_modified(self) -> bool:
        """检查文件是否已修改。

        语义仍是"内容与基准不同"（删掉又敲回同样内容 → 未修改），但不再每次
        击键都 toPlainText() 整份缓冲区：revision 等于基准 → 未修改；长度不同
        → 已修改；只有长度相同时才做一次内容比较，且按 revision 缓存。
        """
        if not self._current_file:
            return False
        if self._in_image_mode:
            return False  # 图片只读，不参与 modified 判定
        doc = self.editor.document()
        rev = doc.revision()
        if rev == self._baseline_revision:
            return False
        if rev == self._mod_cache[0]:
            return self._mod_cache[1]
        # characterCount 含末尾段落符；段落分隔符与 toPlainText 的 \n 一一对应
        if doc.characterCount() - 1 != self._baseline_length:
            val = True
        else:
            val = self.editor.toPlainText() != self._original_content
        self._mod_cache = (rev, val)
        return val

    # ---- 自动保存（崩溃恢复）----
    def _backup_identity(self, path: str) -> str:
        """备份键：本地文件用绝对路径；远程文件用 host+远端路径。

        远程 Explorer 把远端文件下载到
        tempdir/smart_terminal_remote_<alias>/<远端路径> 再交给编辑器打开，
        识别这种临时路径并还原成 `remote://<alias>/<远端路径>`，
        跨会话 / tempdir 变化时仍能对应同一个远端文件。
        """
        abspath = os.path.abspath(path)
        real = os.path.realpath(abspath)
        tmp_root = os.path.realpath(tempfile.gettempdir())
        try:
            rel = os.path.relpath(real, tmp_root)
        except ValueError:
            rel = None
        if rel and not rel.startswith('..'):
            parts = rel.split(os.sep)
            if len(parts) >= 2 and parts[0].startswith('smart_terminal_remote_'):
                alias = parts[0][len('smart_terminal_remote_'):]
                return f"remote://{alias}/" + '/'.join(parts[1:])
        return abspath

    def _backup_paths(self, path: str | None = None) -> tuple[str, str] | None:
        """返回 (备份文件, 元数据文件) 路径；无目标文件时返回 None。

        文件名 = sha1(备份键).autosave / .meta.json
        """
        p = path or self._current_file
        if not p:
            return None
        base = self._recovery_base(p)
        if base in self._recovery_slots:
            base, _ = self._recovery_slots[base]
        return base + '.autosave', base + '.meta.json'

    def _recovery_base(self, path):
        key = hashlib.sha1(self._backup_identity(path).encode('utf-8')).hexdigest()
        return os.path.join(_AUTOSAVE_DIR, key)

    def _claim_recovery(self, path, *, restore, skip=()):
        """Hold an advisory lock for this draft until it is saved or discarded."""
        base = self._recovery_base(path)
        if base in self._recovery_slots:
            return True
        if restore:
            if not os.path.isdir(_AUTOSAVE_DIR):
                return False
            # The unsuffixed record also covers previous app versions.
            candidates = [base]
            candidates.extend(str(p.with_suffix('')) for p in
                              sorted(Path(_AUTOSAVE_DIR).glob(Path(base).name + '.*.autosave')))
        else:
            os.makedirs(_AUTOSAVE_DIR, mode=0o700, exist_ok=True)
            candidates = [base, base + '.' + uuid.uuid4().hex]
        for candidate in candidates:
            if candidate in skip:
                continue
            record = candidate + '.autosave'
            if os.path.isfile(record) != restore:
                continue
            lock = QLockFile(candidate + '.lock')
            lock.setStaleLockTime(0)
            if lock.tryLock(0):
                if os.path.isfile(record) == restore:
                    self._recovery_slots[base] = (candidate, lock)
                    return True
                lock.unlock()
        return False

    def _flush_recovery(self):
        if self._loading:
            return
        self._autosave_tick()
        for path, buffer in self._buffers.items():
            if buffer.dirty and buffer.backup_pending:
                content = buffer.document.toPlainText()
                digest = hashlib.sha1(content.encode('utf-8')).hexdigest()
                if self._write_autosave_backup(content, digest, path=path, encoding=buffer.encoding):
                    buffer.backup_hash = digest
                    buffer.backup_pending = False
        if self._in_image_mode and not any(b.backup_pending for b in self._buffers.values()):
            self._autosave_timer.stop()

    def _autosave_tick(self):
        """30 秒周期：有未保存修改且内容自上次备份后有变化 → 写备份；
        回到未修改状态（撤销 / 外部重载等）→ 顺手清理遗留备份。"""
        if not self._current_file or self._in_image_mode:
            return True
        if not self.is_modified():
            if self._recovery_slots or self._previous_recovery_slots:
                self._remove_autosave_backup()
            return True
        content = self.editor.toPlainText()
        digest = hashlib.sha1(content.encode('utf-8')).hexdigest()
        if digest == self._last_autosave_hash:
            return True
        return self._write_autosave_backup(content, digest)

    def _write_autosave_backup(self, content: str, digest: str, *, path=None, encoding=None):
        """把内容和元数据作为一个 UTF-8 记录原子写入备份目录。"""
        path = path or self._current_file
        try:
            if not self._claim_recovery(path, restore=False):
                return False
            backup_path, meta_path = self._backup_paths(path)
            meta = {
                'path': os.path.abspath(path),
                'identity': self._backup_identity(path),
                'timestamp': time.time(),
                'encoding': encoding or self._file_encoding,
            }
            # One atomic record keeps content and its timestamp consistent.
            with atomic_writer(backup_path, prefix='.stellar-recovery-') as f:
                f.write('STELLAR_RECOVERY_V1\n')
                json.dump({'content': content, 'meta': meta}, f, ensure_ascii=False)
            try:
                os.remove(meta_path)
            except FileNotFoundError:
                pass  # 新格式不再创建独立元数据文件，缺失是预期情况
            except OSError:
                logger.debug('obsolete recovery metadata cleanup failed', exc_info=True)
            if path == self._current_file:
                self._last_autosave_hash = digest
            self._clear_previous_recovery_slots(path)
            return True
        except OSError:
            # 写备份失败（磁盘满 / 权限等）不打扰用户，下个周期再试
            pass

    def _remove_autosave_backup(self, path: str | None = None):
        """删除 path（默认当前文件）对应的备份与元数据，幂等。"""
        target = path or self._current_file
        if target is None:
            return
        base = self._recovery_base(target)
        slot = self._recovery_slots.pop(base, None)
        if slot:
            self._delete_recovery_slot(slot)
        self._clear_previous_recovery_slots(target)
        if path is None or path == self._current_file:
            self._last_autosave_hash = None

    @staticmethod
    def _delete_recovery_slot(slot):
        prefix, lock = slot
        try:
            for suffix in ('.autosave', '.meta.json'):
                Path(prefix + suffix).unlink(missing_ok=True)
        except OSError:
            logger.debug("recovery cleanup failed", exc_info=True)
        finally:
            lock.unlock()

    def _clear_previous_recovery_slots(self, path):
        for slot in self._previous_recovery_slots.pop(path, []):
            self._delete_recovery_slot(slot)

    def _retain_recovery_on_rename(self, old, new):
        previous = self._previous_recovery_slots.pop(old, [])
        slot = self._recovery_slots.pop(self._recovery_base(old), None)
        if slot:
            previous.append(slot)
        if previous:
            self._previous_recovery_slots.setdefault(new, []).extend(previous)

    def _maybe_restore_autosave(self, file_path: str, disk_content: str) -> str | None:
        """打开文件时检查崩溃恢复备份。

        返回要载入编辑器的备份内容；无备份 / 与磁盘一致（删备份）/
        用户拒绝（删备份）时返回 None。
        """
        base = self._recovery_base(file_path)
        skipped = set()
        while self._claim_recovery(file_path, restore=True, skip=skipped):
            prefix, lock = self._recovery_slots[base]
            content = self._read_recovery_draft(file_path, disk_content)
            if content is not None:
                return content
            skipped.add(prefix)
            # Unreadable records stay on disk for inspection.
            if self._recovery_slots.pop(base, None):
                lock.unlock()
        return None

    def _read_recovery_draft(self, file_path, disk_content):
        paths = self._backup_paths(file_path)
        if paths is None:
            return None
        backup_path, meta_path = paths
        if not os.path.isfile(backup_path):
            return None
        try:
            with open(backup_path, 'r', encoding='utf-8') as f:
                backup_content = f.read()
        except (OSError, UnicodeError):
            return None
        meta = None
        if backup_content.startswith('STELLAR_RECOVERY_V1\n'):
            try:
                record = json.loads(backup_content.split('\n', 1)[1])
                backup_content, meta = record['content'], record['meta']
                if not isinstance(backup_content, str) or not isinstance(meta, dict):
                    return None
            except (ValueError, KeyError, TypeError):
                return None
        if backup_content == disk_content:
            # 上次其实已保存（或外部已同步），备份没有增量信息
            self._remove_autosave_backup(file_path)
            return None
        # 取备份时间给用户参考；meta 缺失/损坏不影响恢复
        ts_text = ""
        backup_ts = None
        try:
            if meta is None:
                with open(meta_path, 'r', encoding='utf-8') as f:
                    meta = json.load(f)
            ts = meta.get('timestamp')
            if ts:
                backup_ts = float(ts)
                ts_text = time.strftime(
                    '%Y-%m-%d %H:%M:%S', time.localtime(backup_ts))
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):  # 备份元数据损坏：按无备份处理
            pass

        # 磁盘文件是否比备份更新：若是，恢复旧备份会覆盖较新的磁盘内容（数据丢失）。
        # 这种情况下默认选「否」并改用警示文案，避免顺手回车把新内容盖掉。
        disk_newer = False
        disk_ts_text = ""
        try:
            disk_mtime = os.path.getmtime(file_path)
            if backup_ts is not None and disk_mtime - backup_ts > 1.0:
                disk_newer = True
                disk_ts_text = time.strftime(
                    '%Y-%m-%d %H:%M:%S', time.localtime(disk_mtime))
        except OSError:  # 尽力而为，失败不影响主流程
            pass

        if disk_newer:
            msg = t("editor.autosave_restore_msg_stale",
                    name=os.path.basename(file_path),
                    time=ts_text or "?", disk=disk_ts_text or "?")
            default_btn = QMessageBox.StandardButton.No
        else:
            msg = t("editor.autosave_restore_msg",
                    name=os.path.basename(file_path), time=ts_text or "?")
            default_btn = QMessageBox.StandardButton.Yes
        reply = QMessageBox.question(
            self,
            t("editor.autosave_restore_title"),
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            default_btn,
        )
        if reply == QMessageBox.StandardButton.Yes:
            return backup_content
        self._remove_autosave_backup(file_path)
        return None

    # ---- 外部文件变更检测 ----
    def _start_watching(self, path: str | None):
        """开始监听 path；先移除之前监听的所有文件"""
        self._stop_watching()
        if not path:
            return
        try:
            if os.path.isfile(path):
                self._file_watcher.addPath(path)
                self._known_mtime = os.path.getmtime(path)
        except OSError:
            self._known_mtime = None

    def _stop_watching(self):
        watched = self._file_watcher.files()
        if watched:
            self._file_watcher.removePaths(watched)
        self._known_mtime = None

    def _refresh_known_mtime(self):
        """自己保存后调用：刷新已知 mtime 并把路径重新加入监听
        （部分平台在文件被替换/重命名后会丢失监听）"""
        if not self._current_file:
            return
        try:
            self._known_mtime = os.path.getmtime(self._current_file)
        except OSError:
            self._known_mtime = None
        if self._current_file not in self._file_watcher.files() and os.path.isfile(
            self._current_file
        ):
            self._file_watcher.addPath(self._current_file)

    def _on_watched_file_changed(self, path: str):
        # 不再用时间窗盲目屏蔽（那会漏掉这期间真实的外部改动）。我们自己的保存
        # 由 _handle_external_change 里的字节指纹比对识别，见 _last_saved_hash。
        if path != self._current_file:
            return
        # 去抖：rename-保存模式可能短时间内多次触发，统一延后处理
        if self._external_change_timer is None:
            self._external_change_timer = QTimer(self)
            self._external_change_timer.setSingleShot(True)
            self._external_change_timer.timeout.connect(self._handle_external_change)
        self._external_change_timer.start(150)

    def _handle_external_change(self):
        path = self._current_file
        if not path:
            return
        if self._preview_path == path and not os.path.isfile(path) and not self.is_modified():
            self._close_editor()
            return
        # 文件被删除：保留缓冲区，下次 save 会重建；不再重复弹。
        # 文件树里删的（on_path_deleted 已打标记）不再弹模态。
        if not os.path.isfile(path):
            if not self._file_missing:
                QMessageBox.warning(
                    self,
                    t("editor.file_changed_title"),
                    t("editor.file_deleted_msg", name=os.path.basename(path)),
                )
                self._file_missing = True
                self._update_title()
            self._known_mtime = None
            return

        # Atomic replacements can remove the watch even when decoding fails.
        if path not in self._file_watcher.files():
            self._file_watcher.addPath(path)
        if self._in_image_mode:
            reader = QImageReader(path)
            reader.setAutoTransform(True)
            image = reader.read()
            if not image.isNull():
                self._image_pixmap = QPixmap.fromImage(image)
                self._apply_image_to_label()
                self._file_missing = False
                self._update_title()
            return

        try:
            new_mtime = os.path.getmtime(path)
        except OSError:
            return

        try:
            raw = _read_editor_bytes(path)
        except _EditorFileTooLargeError as e:
            self._notify_file_too_large(e.size)
            self._known_mtime = new_mtime
            return
        except Exception as e:
            QMessageBox.warning(self, t("editor.error"), t("editor.read_error", error=e))
            return

        # 磁盘上正是我们自己刚写下的字节 → 是自己的保存（哪怕保存后又继续打字，
        # 使缓冲区与磁盘已不同），不是外部改动。静默同步 mtime/监听即可，不弹窗、
        # 不重载。这取代了旧的 1.5s 时间窗，且不会漏掉真实的外部改动。
        if self._last_saved_hash and hashlib.sha1(raw).hexdigest() == self._last_saved_hash:
            self._known_mtime = new_mtime
            if path not in self._file_watcher.files():
                self._file_watcher.addPath(path)
            return
        self._last_saved_hash = None
        if _looks_binary(raw):
            QMessageBox.warning(self, t("editor.binary_title"), t("editor.binary_msg"))
            self._known_mtime = new_mtime
            return
        new_content, new_encoding = _decode_with_fallback(raw)

        # 内容相同（不同进程写入了相同字节）：仅同步 mtime
        if new_content == self.editor.toPlainText():
            self._original_content = new_content
            self._file_encoding = new_encoding
            self._file_eol = _detect_eol(raw)
            self._file_missing = False
            self._mark_baseline()
            self._disk_content_hash = hashlib.sha256(raw).hexdigest()
            self._disk_content_path = path
            self._known_mtime = new_mtime
            self._remove_autosave_backup()
            self._update_title()
            return

        if self.is_modified():
            reply = QMessageBox.question(
                self,
                t("editor.file_changed_title"),
                t("editor.file_changed_with_local_msg", name=os.path.basename(path)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                # 保留本地；字节基线保持不变，后续自动保存仍需避让磁盘改动。
                self._known_mtime = new_mtime
                if path not in self._file_watcher.files():
                    self._file_watcher.addPath(path)
                return

        # 干净状态或用户同意丢弃：静默重载，并尽量保留光标位置
        cursor_pos = self.editor.textCursor().position()
        scroll = self.editor.verticalScrollBar().value()
        self._loading = True
        try:
            self.editor.setPlainText(new_content)
        finally:
            self._loading = False
        self._file_missing = False
        self._original_content = new_content
        self._disk_content_hash = hashlib.sha256(raw).hexdigest()
        self._disk_content_path = path
        self._file_encoding = new_encoding
        self._file_eol = _detect_eol(raw)
        self._mark_baseline()
        self._known_mtime = new_mtime
        # 重载后已与磁盘一致，本地修改的崩溃恢复备份不再有意义
        self._remove_autosave_backup()
        try:
            cur = self.editor.textCursor()
            cur.setPosition(min(cursor_pos, self.editor.document().characterCount() - 1))
            self.editor.setTextCursor(cur)
        except Exception:
            logger.debug("_handle_external_change: suppressed exception", exc_info=True)
        self.editor.verticalScrollBar().setValue(scroll)
        if self._in_md_preview:
            self._render_md_preview()
        self._update_title()
        if path not in self._file_watcher.files():
            self._file_watcher.addPath(path)

    def _prompt_save_before_quit(self) -> bool:
        """退出应用前对本窗格的未保存改动弹确认。

        返回 False = 用户点了取消（应中止关闭）；True = 已保存 / 已丢弃 / 无改动，
        可继续退出。与 _close_editor 不同：不做控件级清理（应用即将退出，多余）。
        保存失败也返回 False，宁可中止退出也不丢数据。
        """
        if not self.is_modified():
            return True
        self._confirming_file_close = True
        try:
            reply = QMessageBox.question(
                self, t("editor.save_changes_title"),
                t("editor.save_changes_msg", name=os.path.basename(self._current_file or "")),
                QMessageBox.StandardButton.Save |
                QMessageBox.StandardButton.Discard |
                QMessageBox.StandardButton.Cancel
            )
            if reply == QMessageBox.StandardButton.Save:
                return self.save_file()
            if reply == QMessageBox.StandardButton.Cancel:
                return False
            return True  # Discard
        finally:
            self._confirming_file_close = False

    def _close_editor(self, *, prefer_path=None):
        """关闭编辑器"""
        if not self._prompt_save_before_quit():
            return

        # 关闭前记住视图位置，之后重新打开该文件仍能回到原位
        self._save_view_state()

        # 正常关闭（已保存 / 无修改 / 明确丢弃）：停自动保存定时器并清理备份。
        # 删除是幂等的；Save 分支在 save_file 里已删，这里再调无副作用。
        self._autosave_timer.stop()
        self._remove_autosave_backup()
        self._last_autosave_hash = None

        self._stop_watching()

        # 多标签：只关当前文件的标签，切到邻座标签，窗格保留
        cur = self._current_file
        paths = self._tab_paths()
        if cur in paths and len(paths) > 1:
            closed_idx = paths.index(cur)
            self._remove_tab_by_path(cur)
            # 先清空当前状态再装载邻座：脏判定已在上方处理过（保存/丢弃），
            # 留着旧基准会让 open_file 再弹一次提示
            self._current_file = None
            self._original_content = ""
            self.editor.blockSignals(True)
            self.editor.clear()
            self.editor.blockSignals(False)
            while self.tab_bar.count():
                idx = min(closed_idx, self.tab_bar.count() - 1)
                neighbor = prefer_path if prefer_path in self._tab_paths() else self.tab_bar.tabData(idx)
                if self.open_file(neighbor):
                    return
                # A vanished image or unreadable clean file must not strand the
                # remaining tabs with an empty editor and no current document.
                self._remove_tab_by_path(neighbor)

        # 最后一个标签：走原有清空窗格路径
        self._preview_path = None
        self._tab_guard = True
        try:
            while self.tab_bar.count():
                closed_path = self.tab_bar.tabData(0)
                self.tab_bar.removeTab(0)
                self._release_remote_tab(closed_path)
        finally:
            self._tab_guard = False
        self._refresh_tab_strip_visibility()
        self._current_file = None
        self._file_encoding = "utf-8"
        self._file_eol = "\n"
        self._file_missing = False
        self._original_content = ""
        self.editor.clear()
        # 复位图片预览与 Markdown 预览
        self._in_image_mode = False
        self._image_pixmap = None
        self._image_label.clear()
        self._set_md_support(False)
        self._stack.setCurrentIndex(0)
        self._update_title()
        self.editor_closed.emit()

    # ---- 文件树改名/删除联动（由 EditorArea.on_path_renamed/on_path_deleted 调用）----
    @staticmethod
    def _map_renamed(path: str, old: str, new: str) -> str | None:
        """path 等于 old 或在 old 目录之下 → 映射到 new 之下；否则 None。"""
        if not path:
            return None
        if path == old:
            return new
        prefix = old.rstrip(os.sep) + os.sep
        if path.startswith(prefix):
            return os.path.join(new, path[len(prefix):])
        return None

    def _apply_path_renamed(self, old: str, new: str):
        """文件树里改名/移动后把本窗格的路径换过去：不重载缓冲区、不改脏状态。"""
        for stack in (self._md_back, self._md_forward):
            updated = []
            for path, *position in stack:
                target = self._map_renamed(path, old, new) or path
                if Path(target).suffix.lower() in ('.md', '.markdown'):
                    updated.append((target, *position))
            stack[:] = updated
        self._sync_nav_buttons()
        # 1) 标签条：tabData 是唯一事实来源，逐个映射
        self._tab_guard = True
        try:
            for i in range(self.tab_bar.count()):
                previous_path = self.tab_bar.tabData(i)
                mapped = self._map_renamed(previous_path, old, new)
                if mapped is None:
                    continue
                if previous_path in self._buffers:
                    buffer = self._buffers[mapped] = self._buffers.pop(previous_path)
                    if buffer.dirty:
                        self._retain_recovery_on_rename(previous_path, mapped)
                        content = buffer.document.toPlainText()
                        digest = hashlib.sha1(content.encode('utf-8')).hexdigest()
                        written = self._write_autosave_backup(content, digest, path=mapped, encoding=buffer.encoding)
                        buffer.backup_hash = digest if written else None
                        buffer.backup_pending = not written
                        if not written:
                            self._autosave_timer.start()
                if previous_path == self._preview_path:
                    self._preview_path = mapped
                self.tab_bar.setTabData(i, mapped)
                self._refresh_file_tab(i)
                self.tab_bar.setTabToolTip(i, mapped)
                if previous_path != mapped:
                    self._release_remote_tab(previous_path)
        finally:
            self._tab_guard = False
        # 2) 当前文件
        cur = self._current_file
        mapped = self._map_renamed(cur, old, new)
        if mapped is None:
            return
        # 视图位置记录随路径迁移
        state = _VIEW_STATE_REGISTRY.pop(os.path.abspath(cur), None)
        if state is not None:
            _VIEW_STATE_REGISTRY[os.path.abspath(mapped)] = state
        # 崩溃恢复备份：键含路径，旧键作废；有未保存改动就按新键立即重写一份
        self._retain_recovery_on_rename(cur, mapped)
        self._last_autosave_hash = None
        self._current_file = mapped
        if self._disk_content_path == cur:
            self._disk_content_path = mapped
        self._file_missing = False
        if not self._in_image_mode and self.is_modified():
            self._autosave_tick()
        else:
            self._clear_previous_recovery_slots(mapped)
        # 监听换到新路径（_known_mtime 随之刷新）
        if not self._in_image_mode:
            self._start_watching(mapped)
        self._update_title()

    def _apply_path_deleted(self, path: str):
        """文件树里删除后：当前文件打标记（不弹窗，缓冲区保留），其它标签直接摘掉。"""
        prefix = path.rstrip(os.sep) + os.sep
        cur = self._current_file
        for tab_path in list(self._tab_paths()):
            if tab_path == cur:
                continue
            if tab_path == path or (tab_path and tab_path.startswith(prefix)):
                buffer = self._buffers.get(tab_path)
                if not buffer or not buffer.dirty:
                    self._remove_tab_by_path(tab_path)
        if cur and (cur == path or cur.startswith(prefix)):
            self._file_missing = True
            self._known_mtime = None
            self._update_title()

    def get_current_file(self) -> str:
        """获取当前打开的文件路径"""
        return self._current_file

    def _compact_header(self):
        compact = self._md_preview_supported and self.width() < 420
        self.more_btn.setVisible(compact)
        self.read_btn.setVisible(self._md_preview_supported and not compact)
        for button in (self.ai_btn, self.split_h_btn, self.split_v_btn):
            button.setVisible(not compact)

    def _more_actions(self):
        menu = QMenu(self)
        for button in (self.read_btn, self.ai_btn, self.split_h_btn, self.split_v_btn):
            label = re.split(r'[\n（(]', button.toolTip(), 1)[0].strip()
            action = menu.addAction(label, button.click)
            action.setEnabled(button.isEnabled())
            if button.isCheckable():
                action.setCheckable(True)
                action.setChecked(button.isChecked())
        menu.exec(self.more_btn.mapToGlobal(QPoint(0, self.more_btn.height())))
        menu.deleteLater()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._compact_header()
        if self._in_image_mode and self._image_pixmap is not None:
            self._apply_image_to_label()


class EditorArea(QWidget):
    """编辑器组容器：用嵌套 QSplitter 容纳多个 FileEditorWidget 窗格，
    支持无限层级的左右 / 上下分屏（仿 VS Code 编辑器组）。

    - 每个窗格是一个独立的 FileEditorWidget，拥有各自的文件、修改状态、查找栏。
    - 点击某个窗格使其成为「活动窗格」；文件树打开文件时落到活动窗格。
    - 关闭某个窗格会回收空间并塌缩只剩一个子节点的嵌套 splitter；
      关闭最后一个窗格则发 all_closed（由主窗口隐藏整个编辑器区）。

    对外它就是一个普通 widget，可被放进任意 splitter；放置 / 显隐 / indexOf
    等"容器级"操作针对 EditorArea 本身，open/save/字体等"窗格级"操作针对活动窗格。
    """

    all_closed = pyqtSignal()       # 最后一个窗格被关闭
    active_changed = pyqtSignal()   # 活动窗格发生变化
    file_saved = pyqtSignal(str)    # 任一窗格保存文件（转发）
    ai_completion_toggled = pyqtSignal(bool)  # 任一窗格切换 AI 补全（转发给主窗口）
    word_wrap_toggled = pyqtSignal(bool)  # 右键菜单切换自动换行（转发给主窗口落盘）
    auto_save_toggled = pyqtSignal(bool)  # 右键菜单切换自动保存（转发给主窗口落盘）

    def __init__(self, theme: dict = None, parent=None):
        super().__init__(parent)
        self.theme = theme or {}
        self._panes: list[FileEditorWidget] = []
        self._active: FileEditorWidget | None = None
        # 统一字号（与终端联动）；新建窗格——含初始/分屏/重开——都继承它
        self._font_family = ""
        self._editor_point_size: int = 12
        # AI 补全开关（全局一致）；新建窗格继承它
        self._ai_completion_enabled: bool = False
        # 自动换行开关（全局一致）；新建窗格继承它
        self._word_wrap_enabled: bool = False
        # 失焦自动保存开关（全局一致，默认开）；由主窗口按配置覆盖
        self._auto_save_enabled: bool = True

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)

        # 初始单窗格直接由布局持有；分屏后 _root 变成顶层 QSplitter
        first = self._create_pane()
        self._root = first
        self._layout.addWidget(first)
        self._set_active(first)

    # ---------- 窗格创建 / 活动态 ----------

    def _create_pane(self) -> FileEditorWidget:
        pane = FileEditorWidget(theme=self.theme)
        pane.split_h_requested.connect(lambda p=pane: self.split_pane(p, Qt.Orientation.Horizontal))
        pane.split_v_requested.connect(lambda p=pane: self.split_pane(p, Qt.Orientation.Vertical))
        pane.move_left_requested.connect(lambda p=pane: self.move_pane_left(p))
        pane.move_up_requested.connect(lambda p=pane: self.move_pane_up(p))
        pane.editor_closed.connect(lambda p=pane: self._on_pane_close_requested(p))
        pane.pane_focused.connect(lambda p=pane: self._set_active(p))
        pane.file_saved.connect(self.file_saved)
        pane.ai_completion_toggled.connect(self.ai_completion_toggled)
        self._panes.append(pane)
        if self._font_family:
            pane.set_font_family(self._font_family)
        # 新窗格继承当前统一字号，保证与终端字号联动
        self._apply_point_size_to_pane(pane, self._editor_point_size)
        # 新窗格继承当前 AI 补全开关
        pane.set_ai_completion_enabled(self._ai_completion_enabled)
        # 新窗格继承当前自动换行开关
        pane.set_word_wrap(self._word_wrap_enabled)
        return pane

    def set_ai_completion_enabled(self, enabled: bool):
        """统一设置所有窗格的 AI 补全开关，并记住它供新窗格继承。"""
        self._ai_completion_enabled = bool(enabled)
        for p in self._panes:
            p.set_ai_completion_enabled(self._ai_completion_enabled)

    def set_word_wrap_enabled(self, enabled: bool):
        """统一设置所有窗格的自动换行，并记住它供新窗格继承。"""
        self._word_wrap_enabled = bool(enabled)
        for p in self._panes:
            p.set_word_wrap(self._word_wrap_enabled)

    def is_word_wrap_enabled(self) -> bool:
        """当前自动换行状态（供右键菜单显示勾选态）。"""
        return self._word_wrap_enabled

    def set_auto_save_enabled(self, enabled: bool):
        """设置失焦自动保存开关（全局一致）。"""
        self._auto_save_enabled = bool(enabled)

    def is_auto_save_enabled(self) -> bool:
        """当前自动保存状态（供右键菜单显示勾选态）。"""
        return self._auto_save_enabled

    def auto_save_all_dirty(self) -> int:
        """把所有有未保存改动的窗格静默存盘，返回实际保存的窗格数。

        由主窗口在「焦点离开编辑器」「窗口失活」时调用；关闭时不需要——
        那里已有明确的保存/丢弃询问流程。
        """
        if (not self._auto_save_enabled
                or getattr(self.window(), '_checking_window_close', False)
                or getattr(self.window(), '_closing_in_progress', False)
                or any(p._confirming_file_close for p in self._panes)):
            return 0
        saved = 0
        for p in list(self._panes):
            try:
                if p._loading:
                    continue
                saved += p._save_background_documents()
                if p.auto_save_if_dirty():
                    saved += 1
            except RuntimeError:
                # 窗格在遍历期间被销毁（分屏关闭等）：跳过即可
                logger.debug("auto_save_all_dirty: pane gone", exc_info=True)
        return saved

    def _apply_point_size_to_pane(self, pane: 'FileEditorWidget', point_size: int):
        pane.set_editor_point_size(point_size)

    def set_editor_font_family(self, family):
        if self._font_family != family:
            self._font_family = family
            for pane in self._panes:
                pane.set_font_family(family)

    def set_editor_font_size(self, point_size: int):
        """统一设置所有窗格字号并记住它，使后续新建窗格继承同一字号——
        这是「编辑器与终端字号联动」的单一入口，由主窗口的全局缩放驱动。"""
        self._editor_point_size = point_size
        for p in self._panes:
            self._apply_point_size_to_pane(p, point_size)

    def _set_active(self, pane: FileEditorWidget):
        if pane is self._active or pane not in self._panes:
            return
        self._active = pane
        self._refresh_active_indicators()
        self.active_changed.emit()

    def _refresh_active_indicators(self):
        multi = len(self._panes) > 1
        for p in self._panes:
            p.set_active(p is self._active and multi, show_indicator=multi)

    @property
    def active_pane(self) -> FileEditorWidget | None:
        return self._active

    def close_focused_pane(self) -> bool:
        """关闭当前活动（聚焦）的编辑窗格，行为与点该窗格的 × 按钮完全一致：
        会走未保存提示，最后一个窗格则交主窗口隐藏整个编辑区。

        供 Cmd+W 在焦点落在编辑器里时调用。成功发起关闭返回 True。
        """
        pane = self._active
        if pane is None or pane not in self._panes:
            return False
        pane._close_editor()
        return True

    @property
    def panes(self) -> list:
        return list(self._panes)

    # ---------- 退出前的未保存防护 ----------

    def has_unsaved(self) -> bool:
        """任一窗格有未保存改动。"""
        return any(p.is_modified() or any(b.dirty for b in p._buffers.values())
                   for p in self._panes)

    def prompt_save_all(self) -> bool:
        """退出前逐个提示保存有改动的窗格（供 MainWindow.closeEvent 调用）。

        返回 False 表示用户在某个窗格点了取消 → 调用方应中止关闭。
        """
        for pane in list(self._panes):
            try:
                dirty = [path for path, buf in pane._buffers.items() if buf.dirty]
                if pane.is_modified():
                    dirty.insert(0, pane.get_current_file())
                for path in dirty:
                    self._set_active(pane)
                    if not pane.open_file(path) or not pane._prompt_save_before_quit():
                        return False
            except Exception:
                logger.exception("Could not confirm all edited documents")
                return False
        return True

    def clear_recovery_after_confirmed_close(self):
        for pane in self._panes:
            if pane.get_current_file():
                pane._save_reading_position()
                pane._remove_autosave_backup()
            for path in pane._buffers:
                pane._remove_autosave_backup(path)

    def flush_autosave_all(self):
        """强制退出路径（Ctrl+C / 强制关闭）：不弹窗，但同步刷每个有改动窗格的
        崩溃恢复备份，保证下次打开可恢复、不丢数据。"""
        for pane in list(self._panes):
            try:
                pane._flush_recovery()
            except Exception:
                # 崩溃恢复的最后防线：一个窗格失败不能拖累其它窗格备份，
                # 但绝不能静默——否则用户以为已备份、实则丢数据无从排查
                logger.exception("crash-recovery autosave flush failed for a pane")

    def _styled_splitter(self, orientation) -> QSplitter:
        splitter = QSplitter(orientation)
        splitter.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        splitter.setHandleWidth(2)
        accent = self.theme.get('accent', '#667eea')
        border = self.theme.get('border', '#3d3d5c')
        splitter.setStyleSheet(f"""
            QSplitter::handle {{ background-color: {border}; }}
            QSplitter::handle:hover {{ background-color: {accent}; }}
        """)
        return splitter

    # ---------- 分屏 ----------

    def split_pane(self, pane: FileEditorWidget, orientation):
        """把 pane 一分为二，新窗格复制 pane 当前打开的文件。"""
        if pane not in self._panes:
            return
        new_pane = self._create_pane()
        # _create_pane 已让新窗格继承当前统一字号（含 font-size 样式表），
        # 与终端及其它窗格保持联动，无需再单独复制字号。
        path = pane.get_current_file()
        if path and pane.is_modified():
            document = QTextDocument(new_pane)
            document.setDocumentLayout(QPlainTextDocumentLayout(document))
            document.setPlainText(pane.editor.toPlainText())
            cursor = QTextCursor(document)
            cursor.setPosition(pane.editor.textCursor().anchor())
            cursor.setPosition(pane.editor.textCursor().position(), QTextCursor.MoveMode.KeepAnchor)
            new_pane._buffers[path] = _FileBuffer(
                document, pane._original_content, pane._file_encoding, pane._file_eol,
                pane._disk_content_hash, None, True, cursor, pane.editor.verticalScrollBar().value())
        if path:
            new_pane.open_file(path)

        parent = pane.parent()
        if isinstance(parent, QSplitter):
            parent_splitter = parent
            index = parent_splitter.indexOf(pane)
            if parent_splitter.orientation() == orientation:
                # 同方向：直接在 pane 后插入，把它占的空间一分为二
                sizes = parent_splitter.sizes()
                parent_splitter.insertWidget(index + 1, new_pane)
                if index < len(sizes):
                    orig = sizes[index]
                    new_sizes = list(sizes)
                    new_sizes[index] = orig // 2
                    new_sizes.insert(index + 1, orig - orig // 2)
                    if len(new_sizes) == parent_splitter.count():
                        parent_splitter.setSizes(new_sizes)
            else:
                # 异方向：把 pane 包进一个新方向的 splitter
                sizes = parent_splitter.sizes()
                new_splitter = self._styled_splitter(orientation)
                new_splitter.addWidget(pane)       # 把 pane 从父 splitter 移入新 splitter
                new_splitter.addWidget(new_pane)
                parent_splitter.insertWidget(index, new_splitter)
                if sizes and len(sizes) == parent_splitter.count():
                    parent_splitter.setSizes(sizes)
                self._split_evenly(new_splitter, orientation)
        else:
            # pane 是根（单窗格，直接被布局持有）
            self._layout.removeWidget(pane)
            new_splitter = self._styled_splitter(orientation)
            new_splitter.addWidget(pane)
            new_splitter.addWidget(new_pane)
            self._root = new_splitter
            self._layout.addWidget(new_splitter)
            self._split_evenly(new_splitter, orientation)

        pane.show()
        new_pane.show()
        self._refresh_active_indicators()
        self._set_active(new_pane)
        new_pane.editor.setFocus()

    def _split_evenly(self, splitter: QSplitter, orientation):
        if orientation == Qt.Orientation.Horizontal:
            extent = splitter.width() if splitter.width() > 0 else max(self.width(), 600)
        else:
            extent = splitter.height() if splitter.height() > 0 else max(self.height(), 400)
        splitter.setSizes([extent // 2, extent - extent // 2])

    # ---------- 关闭 / 塌缩 ----------

    def _on_pane_close_requested(self, pane: FileEditorWidget):
        """某窗格点了关闭按钮（此时它已自行清空文件并发 editor_closed）。"""
        if len(self._panes) <= 1:
            # 最后一个窗格：不销毁，交给主窗口隐藏整个编辑器区
            self.all_closed.emit()
            return
        self.close_pane(pane)

    def close_pane(self, pane: FileEditorWidget):
        if pane not in self._panes or len(self._panes) <= 1:
            return
        # 窗格销毁前记住其文件的视图位置（经 _close_editor 来的路径里文件已清空，此调用为无害空操作）
        pane._save_view_state()
        parent = pane.parent()
        parent_sizes = parent.sizes() if isinstance(parent, QSplitter) else None
        close_index = parent.indexOf(pane) if isinstance(parent, QSplitter) else -1

        was_active = pane is self._active
        self._panes.remove(pane)
        pane.setParent(None)
        pane.deleteLater()

        # 在局部父 splitter 内把空出的空间并给相邻窗格（其它窗格尺寸不变）
        if isinstance(parent, QSplitter) and parent_sizes and 0 <= close_index < len(parent_sizes):
            freed = parent_sizes[close_index]
            new_sizes = parent_sizes[:close_index] + parent_sizes[close_index + 1:]
            if new_sizes:
                give = close_index - 1 if close_index - 1 >= 0 else 0
                new_sizes[give] += freed
                if len(new_sizes) == parent.count():
                    parent.setSizes(new_sizes)

        self._collapse_singleton(parent)

        if was_active and self._panes:
            self._active = None
            self._set_active(self._panes[0])
            self._panes[0].editor.setFocus()
        self._refresh_active_indicators()

    def _collapse_singleton(self, splitter):
        """某 splitter 关闭后只剩一个子组件时，解除这层嵌套，让剩余窗格自动扩展。"""
        while isinstance(splitter, QSplitter) and splitter.count() == 1:
            if splitter is self._root:
                # 根 splitter 只剩一个子组件 → 子组件成为新根，直接由布局持有
                child = splitter.widget(0)
                self._layout.removeWidget(splitter)
                child.setParent(None)
                self._root = child
                self._layout.addWidget(child)
                child.show()
                splitter.deleteLater()
                break
            parent = splitter.parent()
            if not isinstance(parent, QSplitter):
                break
            child = splitter.widget(0)
            gp_index = parent.indexOf(splitter)
            gp_sizes = parent.sizes()
            child.setParent(None)
            parent.insertWidget(gp_index, child)
            splitter.setParent(None)
            splitter.deleteLater()
            if len(gp_sizes) == parent.count():
                parent.setSizes(gp_sizes)
            splitter = parent

    # ---------- 移动窗格（与终端 Move Left / Move Up 行为一致）----------

    def _root_child_of(self, pane: FileEditorWidget):
        """返回顶层 splitter 中包含 pane 的那个直接子组件（pane 本身或其所在的嵌套
        splitter）。顶层不是 splitter（单窗格）时返回 None。"""
        if not isinstance(self._root, QSplitter):
            return None
        w = pane
        while w is not None and w.parent() is not self._root:
            w = w.parent()
        return w

    def can_move_left(self, pane: FileEditorWidget) -> bool:
        """是否可在顶层 splitter 中把 pane 所在的列向左移（左边还有兄弟）。"""
        w = self._root_child_of(pane)
        return w is not None and self._root.indexOf(w) > 0

    def can_move_up(self, pane: FileEditorWidget) -> bool:
        """是否可在 pane 所在的垂直 splitter 中把它上移（上方还有兄弟）。"""
        parent = pane.parent()
        return (
            isinstance(parent, QSplitter)
            and parent.orientation() == Qt.Orientation.Vertical
            and parent.indexOf(pane) > 0
        )

    def move_pane_left(self, pane: FileEditorWidget):
        """在顶层 splitter 内，把 pane 所在的列与左边一列交换位置。"""
        w = self._root_child_of(pane)
        if w is None:
            return
        idx = self._root.indexOf(w)
        if idx <= 0:
            return
        sizes = self._root.sizes()
        self._root.insertWidget(idx - 1, w)
        if len(sizes) == self._root.count():
            sizes[idx], sizes[idx - 1] = sizes[idx - 1], sizes[idx]
            self._root.setSizes(sizes)
        self._set_active(pane)
        pane.editor.setFocus()

    def move_pane_up(self, pane: FileEditorWidget):
        """在 pane 所在的垂直 splitter 内，把它与上方的兄弟交换位置。"""
        parent = pane.parent()
        if not isinstance(parent, QSplitter) or parent.orientation() != Qt.Orientation.Vertical:
            return
        idx = parent.indexOf(pane)
        if idx <= 0:
            return
        sizes = parent.sizes()
        parent.insertWidget(idx - 1, pane)
        if len(sizes) == parent.count():
            sizes[idx], sizes[idx - 1] = sizes[idx - 1], sizes[idx]
            parent.setSizes(sizes)
        self._set_active(pane)
        pane.editor.setFocus()

    # ---------- 窗格级便捷转发 ----------

    # ---------- 文件树联动 ----------

    def on_path_renamed(self, old_path: str, new_path: str):
        """文件树改名/移动了 old_path（文件或目录）→ 所有窗格里指向它（或其下）
        的文件换到 new_path，不重载缓冲区、不改脏状态。否则编辑器会继续按旧路径
        自动保存，在旧位置重建出第二份文件。"""
        old_path = os.path.abspath(old_path)
        new_path = os.path.abspath(new_path)
        if old_path == new_path:
            return
        for pane in list(self._panes):
            try:
                pane._apply_path_renamed(old_path, new_path)
            except RuntimeError:
                pass  # 窗格已销毁

    def on_path_deleted(self, path: str):
        """文件树删除了 path（文件或目录）→ 相关窗格打"已删除"标记，不弹模态。"""
        path = os.path.abspath(path)
        for pane in list(self._panes):
            try:
                pane._apply_path_deleted(path)
            except RuntimeError:  # Qt 对象已销毁（窗口/面板已关）
                pass

    def open_file_in_active(self, file_path: str) -> bool:
        if self._active is None:
            return False
        return self._active.open_from_explorer(file_path)

    def preview_file_in_active(self, path):
        return bool(self._active and self._active.open_from_explorer(path, preview=True))

    def goto_line_in_active(self, line_no: int):
        if self._active is not None:
            self._active.goto_line(line_no)

    def save_active(self) -> bool:
        return bool(self._active and self._active.save_file())

    def save_active_as(self) -> bool:
        return bool(self._active and self._active.save_file_as())

    # ---------- 整组级转发 ----------

    def apply_theme(self, theme: dict):
        self.theme = theme
        for p in self._panes:
            p.apply_theme(theme)
        # 重新着色所有嵌套 splitter 手柄
        for sp in self.findChildren(QSplitter):
            accent = theme.get('accent', '#667eea')
            border = theme.get('border', '#3d3d5c')
            sp.setStyleSheet(f"""
                QSplitter::handle {{ background-color: {border}; }}
                QSplitter::handle:hover {{ background-color: {accent}; }}
            """)

    def apply_language(self):
        for p in self._panes:
            p.apply_language()

    def apply_font(self, font: QFont):
        for p in self._panes:
            p.editor.setFont(font)
            p.editor.setTabStopDistance(
                4 * p.editor.fontMetrics().horizontalAdvance(' ')
            )
