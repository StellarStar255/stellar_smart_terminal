"""
Command Palette
工具栏里的搜索框 + 下拉命令列表，类似 VS Code 顶部的命令面板。
- register(title, callable_, group=None, tooltip=None) 注册一条命令
- clear() 清空注册表（重新注册时用）
- 用户聚焦输入框或按 Cmd+K 时弹出列表；↑↓ 导航；Enter 执行；Esc 关闭

设计原则：完全独立，不依赖具体业务；只依赖 PyQt6。
"""
from dataclasses import dataclass
import re
from typing import Callable, Iterable, List, Optional

from PyQt6.QtCore import Qt, QEvent, QPoint, QRect, QObject, QTimer, pyqtSignal
from PyQt6.QtGui import QCursor, QKeyEvent, QKeySequence
from PyQt6.QtWidgets import (
    QWidget, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QLabel,
    QHBoxLayout, QFrame, QApplication, QPushButton, QSizePolicy, QStyle, QStyleOptionFrame
)

from app_logging import get_logger

logger = get_logger(__name__)


@dataclass
class Command:
    title: str
    run: Callable[[], None]
    group: Optional[str] = None
    tooltip: Optional[str] = None
    search_text: str = ""
    insert: Optional[Callable[[], None]] = None
    edit: Optional[Callable[[], None]] = None
    target: Optional[Callable[[], str]] = None
    setting_state: Optional[str] = None
    category: str = ""
    usage: tuple[int, int] = (0, 0)

    def haystack(self) -> str:
        bits = [self.title]
        if self.group:
            bits.append(self.group)
        if self.tooltip:
            bits.append(self.tooltip)
        if self.category:
            bits.append(self.category)
        if self.search_text:
            bits.append(self.search_text)
        return " · ".join(bits).lower()


def _fuzzy_score(query: str, hay: str) -> int:
    """简单评分：完全子串 > 词起始子串 > 分散字符匹配。
    返回值越大越好；-1 表示不匹配。

    分散匹配只在 query 长度 ≥ 3 时启用，否则短 query 会"乱命中"过多。
    """
    q = query.strip().lower()
    if not q:
        return 0
    h = hay
    # 完整子串
    idx = h.find(q)
    if idx >= 0:
        # 词起始位置（前一个字符是非字母数字）给额外加分
        bonus = 100 if (idx == 0 or not h[idx - 1].isalnum()) else 0
        return 1000 - min(idx, 750) + bonus
    # query 太短，不做分散匹配
    if len(q) < 3:
        return -1
    # 分散字符匹配：每个字符按顺序出现即可；匹配跨度越紧凑分越高
    pos = 0
    first = -1
    last = -1
    for ch in q:
        i = h.find(ch, pos)
        if i < 0:
            return -1
        if first < 0:
            first = i
        last = i
        pos = i + 1
    span = max(1, last - first + 1)
    # 跨度越小越好；query 越长在跨度内越紧密，分越高
    return 100 + int(len(q) * 50 / span)


def _setting_score(words, haystack, score):
    if score >= 250:  # A literal substring can score as low as 250.
        return max(600, score)
    missing = [word for word in words if word not in haystack]
    if not missing:
        return 600
    # With another matching keyword, accept a single mistyped letter in a
    # longer word. Keep ordinary terminal command matching unchanged.
    if len(missing) == 1 and len(words) > 1 and missing[0].isascii() and len(missing[0]) >= 5:
        word = missing[0]
        scores = [
            550 if " ".join(candidate if part == word else part for part in words) in haystack else 500
            for candidate in set(re.findall(r'[a-z]+', haystack))
            if len(candidate) == len(word) and sum(a != b for a, b in zip(word, candidate)) == 1
        ]
        return max(scores, default=-1)
    return -1


def matching_commands(query, commands):
    scored = []
    words = re.findall(r'\w+', query.lower())
    terms = query.lower().split()
    for command in commands:
        haystack = command.haystack()
        score = _fuzzy_score(query, haystack)
        if command.setting_state is not None and words:
            score = _setting_score(words, haystack, score)
        elif len(terms) > 1 and all(term in haystack for term in terms):
            score = max(score, 240)
        if score >= 0:
            scored.append((score, command))
    scored.sort(key=lambda pair: (-pair[0], -pair[1].usage[0], -pair[1].usage[1], pair[1].title.lower()))
    return [command for _, command in scored]


class CommandSearchEdit(QLineEdit):
    """Keep command shortcuts out of an unfinished input-method composition."""
    composing = False

    def placeholder_width(self):
        option = QStyleOptionFrame()
        self.initStyleOption(option)
        option.rect.setWidth(1000)  # Measure style insets independently of current geometry.
        contents = self.style().subElementRect(QStyle.SubElement.SE_LineEditContents, option, self)
        margins = self.textMargins()
        # QLineEdit reserves two additional pixels at either side of its text.
        return (self.fontMetrics().horizontalAdvance(self.placeholderText())
                + option.rect.width() - contents.width() + margins.left() + margins.right() + 4)

    def inputMethodEvent(self, event):
        self.composing = bool(event.preeditString())
        super().inputMethodEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.composing = False


class _OutsideClickFilter(QObject):
    """装在 QApplication 上的独立过滤器：弹层可见时，点击弹层/输入框之外 → 收起，
    Esc → 收起。

    必须是独立对象（而非复用 CommandPalette.eventFilter）——否则同一个过滤器既装在
    app 又装在 line_edit 上，会对 line_edit 的同一次点击触发两次处理：第一次收起、
    第二次又把刚收起的列表展开回来，导致"点了等于没点"。
    """

    def __init__(self, palette: "CommandPalette"):
        super().__init__(palette)
        self._palette = palette

    def eventFilter(self, obj, ev):
        p = self._palette
        if p.popup.isVisible():
            et = ev.type()
            if et in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
                gp = ev.globalPosition().toPoint()
                if not p._point_in_popup_or_input(gp):
                    p._hide_popup()  # 仅收起，不消费事件，点击照常透传
            elif et == QEvent.Type.KeyPress and ev.key() == Qt.Key.Key_Escape:
                if obj is p.line_edit and p.line_edit.composing:
                    return False
                p._clear_and_hide()
                return True
        return super().eventFilter(obj, ev)


class CommandPalette(QWidget):
    """搜索框 + 弹出命令列表组件。"""

    opened = pyqtSignal()

    def __init__(self, placeholder: str = "Search commands…", parent=None):
        super().__init__(parent)
        self._commands: List[Command] = []
        self._context_commands: Callable[[], Iterable[Command]] = tuple
        # 弹层可见期间挂在 app 上的独立过滤器（点外部/Esc 关闭）；独立对象避免双重触发
        self._app_filter_on = False
        self._global_filter = _OutsideClickFilter(self)
        # 首选宽度（像素）。0 表示不强制，沿用布局算出的自然宽度。
        self._preferred_width = 0
        self._setup_ui(placeholder)

    def set_box_width(self, width: int):
        """设置搜索框首选宽度（会被 FlowLayout 与普通工具栏共同遵守）。"""
        self._preferred_width = max(0, int(width))
        self.line_edit.setMinimumWidth(min(self._preferred_width, 120) if self._preferred_width else 120)
        self.updateGeometry()

    def sizeHint(self):
        s = super().sizeHint()
        if self._preferred_width:
            s.setWidth(max(s.width(), self._preferred_width))
        return s

    def minimumSizeHint(self):
        s = super().minimumSizeHint()
        if self._preferred_width:
            s.setWidth(max(s.width(), self.line_edit.placeholder_width()))
        return s

    def _setup_ui(self, placeholder: str):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.line_edit = CommandSearchEdit(self)
        self.line_edit.setPlaceholderText(placeholder)
        self.line_edit.setMinimumWidth(360)
        self.line_edit.setFixedHeight(28)
        self.line_edit.setStyleSheet("""
            QLineEdit {
                background-color: #16213e;
                color: #eaeaea;
                border: 1px solid #3d3d5c;
                border-radius: 4px;
                padding: 2px 8px;
                selection-background-color: #667eea;
            }
            QLineEdit:focus {
                border-color: #667eea;
            }
        """)
        layout.addWidget(self.line_edit)

        # 弹出列表：独立顶层窗口。
        # 关键：用 Tool + WA_ShowWithoutActivating，而不是 Qt::Popup。
        # Qt::Popup 在 show() 时会抢占键盘/鼠标 grab，导致输入框收不到后续按键
        # （打几个字弹出列表后就再也打不了字）。Tool 顶层不抢 grab，输入框保持
        # 焦点可继续输入；列表导航/回车/Esc 由 line_edit 的 eventFilter 处理。
        # 代价：Tool 不会随外部点击自动关闭，靠下方 FocusOut 延迟收起来兜底。
        self.popup = QFrame(
            self.line_edit,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.popup.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.popup.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.popup.setFrameShape(QFrame.Shape.NoFrame)
        self.popup.setStyleSheet("""
            QFrame {
                background-color: #1e1e2e;
                border: 1px solid #3d3d5c;
                border-radius: 4px;
            }
        """)
        pv = QVBoxLayout(self.popup)
        pv.setContentsMargins(2, 2, 2, 2)
        pv.setSpacing(0)

        self.list_widget = QListWidget(self.popup)
        self.list_widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._keyboard_pointer = None
        self.list_widget.setMouseTracking(True)
        self.list_widget.viewport().setMouseTracking(True)
        # 只保留「当前项」一个高亮：去掉单独的 :hover，避免出现蓝+灰两个高亮不同步。
        self.list_widget.setStyleSheet("""
            QListWidget {
                background-color: transparent;
                color: #eaeaea;
                border: none;
                outline: none;
            }
            QListWidget::item {
                padding: 5px 10px;
            }
            QListWidget::item:selected {
                background-color: #667eea;
                color: white;
                border-radius: 3px;
            }
        """)
        self.list_widget.itemActivated.connect(self._on_item_activated)
        self.list_widget.itemClicked.connect(self._on_item_activated)
        # itemEntered can also fire when keyboard scrolling moves a row
        # under a stationary cursor. Only pointer movement should select it.
        # 兜底：非激活的 Tool 窗口在 macOS 上未必持续收到 MouseMove，但 HoverMove 一定到
        # （灰色 :hover 能显示即证明）。用视口的 HoverMove 直接驱动当前项，保证跟随。
        self.list_widget.viewport().installEventFilter(self)
        pv.addWidget(self.list_widget)

        self.empty_label = QLabel("No matches", self.popup)
        self.empty_label.setStyleSheet("color: #888; padding: 10px;")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.hide()
        pv.addWidget(self.empty_label)

        self.details = QWidget(self.popup)
        footer = QVBoxLayout(self.details)
        footer.setContentsMargins(8, 4, 8, 4)
        footer.setSpacing(4)
        self.target_label = QLabel(self.details)
        self.target_label.setTextFormat(Qt.TextFormat.PlainText)
        self.target_label.setWordWrap(True)
        self.target_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        footer.addWidget(self.target_label)
        actions = QHBoxLayout()
        self.insert_button = QPushButton(self.details)
        self.edit_button = QPushButton(self.details)
        for button in (self.insert_button, self.edit_button):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            actions.addWidget(button)
        actions.addStretch()
        footer.addLayout(actions)
        pv.addWidget(self.details)
        self.details.hide()
        self.insert_button.clicked.connect(lambda: self._activate_item(
            self.list_widget.currentItem(), 'insert'))
        self.edit_button.clicked.connect(lambda: self._activate_item(
            self.list_widget.currentItem(), 'edit'))
        self.list_widget.currentItemChanged.connect(lambda *_: self.refresh_current_details())

        # 事件
        self.line_edit.textChanged.connect(self._refresh_popup)
        self.line_edit.installEventFilter(self)

    # ---------- public API ----------

    def register(self, title: str, run: Callable[[], None],
                 group: Optional[str] = None, tooltip: Optional[str] = None):
        if not title or not callable(run):
            return
        self._commands.append(Command(title=title.strip(), run=run, group=group, tooltip=tooltip))

    def clear(self):
        self._commands.clear()

    def set_context_commands(self, provider: Callable[[], Iterable[Command]]):
        """Read commands for the current project and terminal when ranking results."""
        self._context_commands = provider

    def focus_search(self):
        """Cmd+K 入口：聚焦并选中已有文本。"""
        self.line_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.line_edit.selectAll()
        self._refresh_popup(force_show=True)

    def set_placeholder(self, text: str):
        self.line_edit.setPlaceholderText(text)
        self.updateGeometry()

    def set_empty_text(self, text: str):
        self.empty_label.setText(text)

    def set_quick_command_labels(self, insert: str, edit: str):
        native = QKeySequence.SequenceFormat.NativeText
        insert_key = QKeySequence("Alt+Return").toString(native)
        self.insert_button.setText(f"{insert} ({insert_key})")
        self.edit_button.setText(f"{edit} (F2)")

    def apply_theme(self, t: dict):
        """应用主题配色。t 为主题颜色字典，需要的键：
        bg_medium / bg_dark / border / accent / text / text_dim。
        保持组件独立性：只消费传入的颜色，不 import 业务模块。
        """
        self.line_edit.setStyleSheet(f"""
            QLineEdit {{
                background-color: {t.get('input_bg', t['bg_medium'])};
                color: {t['text']};
                border: 1px solid {t['border']};
                border-radius: 4px;
                padding: 2px 8px;
                selection-background-color: {t['accent']};
            }}
            QLineEdit:focus {{
                border-color: {t['accent']};
            }}
        """)
        self.popup.setStyleSheet(f"""
            QFrame {{
                background-color: {t['bg_dark']};
                border: 1px solid {t['border']};
                border-radius: 4px;
            }}
        """)
        self.list_widget.setStyleSheet(f"""
            QListWidget {{
                background-color: transparent;
                color: {t['text']};
                border: none;
                outline: none;
            }}
            QListWidget::item {{
                padding: 5px 10px;
            }}
            QListWidget::item:selected {{
                background-color: {t['accent']};
                color: white;
                border-radius: 3px;
            }}
        """)
        self.empty_label.setStyleSheet(f"color: {t['text_dim']}; padding: 10px;")
        self.target_label.setStyleSheet(
            f"color: {t['text_dim']}; background: transparent; border: none;")
        self.details.setStyleSheet(f"""
            QPushButton {{
                background: {t['bg_medium']};
                color: {t['text']};
                border: 1px solid {t['border']};
                border-radius: 3px;
                padding: 3px 8px;
            }}
            QPushButton:hover {{ border-color: {t['accent']}; }}
        """)

    # ---------- internals ----------

    def _refresh_popup(self, force_show: bool = False):
        query = self.line_edit.text()
        # 当输入为空且未聚焦时，不显示弹层；聚焦但空 → 显示所有命令。
        # force_show 用于鼠标点击/快捷键路径 —— 这些时机调用本函数时，
        # 焦点可能还没切到 line_edit（MousePress 早于 FocusIn），不能拿
        # hasFocus 作为门槛，否则会错误地把刚要弹的层隐藏掉。
        if not force_show and not self.line_edit.hasFocus():
            self._hide_popup()
            return

        items = self._rank(query)
        self.list_widget.clear()

        if not items:
            self.empty_label.show()
            self.list_widget.hide()
        else:
            self.empty_label.hide()
            self.list_widget.show()
            for cmd in items:
                label = cmd.title
                if cmd.setting_state is not None:
                    label = f"{cmd.setting_state} · {label}"
                if cmd.category:
                    label = f"{cmd.category}  ›  {label}"
                if cmd.group:
                    label = f"{cmd.group}  ›  {label}"
                qi = QListWidgetItem(label)
                if cmd.tooltip or cmd.setting_state is not None:
                    qi.setToolTip(cmd.tooltip or label)
                qi.setData(Qt.ItemDataRole.UserRole, cmd)
                self.list_widget.addItem(qi)
            self.list_widget.setCurrentRow(0)

        # 定位弹层在输入框正下方
        self._position_popup()
        # 不抢焦点地显示，确保 line_edit 始终保留键盘焦点以便继续输入。
        opening = not self.popup.isVisible()
        self.popup.show()
        self.popup.raise_()
        # 弹层是不抢焦点的 Tool 窗口，自身不会随外部点击/Esc 关闭；
        # 挂一个应用级过滤器来兜底（见 eventFilter 顶部分支）。
        self._install_global_filter()
        if opening:
            self.opened.emit()

    def refresh_current_details(self):
        item = self.list_widget.currentItem()
        cmd = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        self.details.setVisible(bool(cmd and (cmd.target or cmd.insert or cmd.edit)))
        if cmd is None:
            return
        target = cmd.target() if cmd.target else ""
        self.target_label.setText(target)
        self.target_label.setToolTip(target)
        self.target_label.setVisible(bool(target))
        self.insert_button.setVisible(cmd.insert is not None)
        self.edit_button.setVisible(cmd.edit is not None)

    def _install_global_filter(self):
        if not self._app_filter_on:
            app = QApplication.instance()
            if app is not None:
                app.installEventFilter(self._global_filter)
                self._app_filter_on = True

    def _remove_global_filter(self):
        if self._app_filter_on:
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self._global_filter)
            self._app_filter_on = False

    def _hide_popup(self):
        """统一的收起入口：隐藏弹层并卸掉应用级过滤器。"""
        self.popup.hide()
        self._remove_global_filter()

    def _clear_and_hide(self):
        """清空输入、释放焦点并收起弹层（Esc / 选中命令后用）。"""
        self.line_edit.blockSignals(True)
        try:
            self.line_edit.clear()
        finally:
            self.line_edit.blockSignals(False)
        self.line_edit.clearFocus()
        self._hide_popup()

    def _point_in_popup_or_input(self, global_pt: QPoint) -> bool:
        """全局坐标点是否落在弹层或输入框内（用于判断"点了外部"）。"""
        if self.popup.isVisible() and self.popup.geometry().contains(global_pt):
            return True
        le = self.line_edit
        le_rect = QRect(le.mapToGlobal(QPoint(0, 0)), le.size())
        return le_rect.contains(global_pt)

    def _hide_popup_if_idle(self):
        """输入框失焦后的兜底收起：除非输入框仍持焦、或弹层正被鼠标交互。"""
        if self.line_edit.hasFocus():
            return
        if self.popup.isActiveWindow():
            return
        self._hide_popup()

    def _position_popup(self):
        le = self.line_edit
        bl = le.mapToGlobal(QPoint(0, le.height() + 2))
        width = max(le.width(), 360)
        height = 320
        if not self.details.isHidden():
            rows_height = sum(self.list_widget.sizeHintForRow(row)
                              for row in range(min(12, self.list_widget.count())))
            target_extra = max(0, self.target_label.heightForWidth(width - 20)
                               - self.target_label.sizeHint().height())
            height = min(height, rows_height + self.details.sizeHint().height() + target_extra + 8)
        self.popup.setGeometry(bl.x(), bl.y(), width, height)

    def _rank(self, query: str, limit: Optional[int] = None) -> List[Command]:
        query = query.strip().lower()
        commands = [*self._commands, *self._context_commands()]
        if not query:
            # Use the same project ranking as the frequent commands submenu.
            items = sorted((c for c in commands if c.setting_state is None),
                           key=lambda c: (-c.usage[0], -c.usage[1], (c.group or '').lower(), c.title.lower()))
            return items[:limit]
        return matching_commands(query, commands)[:limit]

    def _on_item_activated(self, item: QListWidgetItem):
        self._activate_item(item, 'run')

    def _activate_item(self, item, action):
        if item is None or not self.popup.isVisible():
            return
        cmd = item.data(Qt.ItemDataRole.UserRole)
        callback = getattr(cmd, action, None)
        if callback is None:
            return
        # 顺序很关键：必须先把 textChanged 信号屏蔽，再 clear() ——
        # 否则 clear() 触发 _refresh_popup，而此刻 line_edit 仍然 hasFocus()，
        # 会把刚 hide 的 popup 立刻 show 回来，导致后续 cmd.run() 切焦点时
        # popup 进入"逻辑可见但视觉不可见"的死状态，下次再点输入框就没反应。
        self._clear_and_hide()
        try:
            callback()
        except Exception as e:
            # 失败信息打到控制台即可；UI 不弹窗以免干扰
            logger.warning(f"[CommandPalette] command failed: {cmd.title}: {e}")

    def eventFilter(self, obj, ev):
        # 析构期间子控件按任意顺序销毁：list_widget 先没了，视口销毁时还会给
        # 本过滤器送 ChildRemoved 等事件，这里访问已删对象抛 RuntimeError；
        # PyQt 对虚函数里的未捕获异常直接 qFatal（关窗口时偶发整进程 abort）。
        try:
            viewport = self.list_widget.viewport()
            line_edit = self.line_edit
        except (AttributeError, RuntimeError):
            # Python GC may clear the wrapper attributes before Qt finishes teardown.
            return False
        # 列表视口的 hover：让光标所在项成为当前项，高亮自然跟随鼠标。
        if obj is viewport:
            if ev.type() in (QEvent.Type.HoverMove, QEvent.Type.MouseMove):
                if self._keyboard_pointer is not None:
                    if QCursor.pos() == self._keyboard_pointer:
                        return False
                    self._keyboard_pointer = None
                it = self.list_widget.itemAt(ev.position().toPoint())
                if it is not None:
                    self.list_widget.setCurrentItem(it)
            return super().eventFilter(obj, ev)

        # 注意：本过滤器只装在 line_edit 上，只处理 line_edit 自己的事件。
        # 点外部/Esc 的全局兜底由独立的 _OutsideClickFilter（装在 app 上）负责，
        # 避免同一过滤器对 line_edit 的同一次点击被调用两次而出现"开→关→开"。
        if obj is line_edit:
            if ev.type() == QEvent.Type.FocusIn:
                # 不在 FocusIn 上自动弹层。所有用户"主动"打开命令面板的入口都已
                # 单独处理：鼠标点击 → MouseButtonPress（force_show）；Cmd+K →
                # focus_search()；打字 → textChanged；方向键 → 下方 KeyPress。
                # FocusIn 反而会在程序性/意外的焦点转移时误触发 —— 典型 bug：
                # V-Split 把当前持焦点的终端 reparent 进新 splitter，Qt 用
                # focusNextChild(TabFocusReason) 把焦点甩给工具栏搜索框，导致
                # 搜索菜单莫名弹出。横向 Split 不 reparent 原终端，故无此问题。
                pass
            elif ev.type() == QEvent.Type.FocusOut:
                # Tool 顶层弹层不会随外部点击自动关闭，这里在输入框真正失焦后收起。
                # 延迟一拍：点击列表项会短暂把弹层激活成活动窗口，过早隐藏会丢掉
                # itemClicked；延迟后在 _hide_popup_if_idle 里再判断是否真的该收。
                QTimer.singleShot(150, self._hide_popup_if_idle)
            elif ev.type() == QEvent.Type.KeyPress:
                ke: QKeyEvent = ev
                key = ke.key()
                if self.line_edit.composing:
                    return False
                if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                    self._keyboard_pointer = QCursor.pos()
                    if not self.popup.isVisible():
                        self._refresh_popup()
                    row = self.list_widget.currentRow()
                    n = self.list_widget.count()
                    if n > 0:
                        if key == Qt.Key.Key_Down:
                            self.list_widget.setCurrentRow((row + 1) % n)
                        else:
                            self.list_widget.setCurrentRow((row - 1) % n)
                    return True
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    item = self.list_widget.currentItem()
                    mods = ke.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
                    action = 'insert' if mods == Qt.KeyboardModifier.AltModifier else 'run'
                    self._activate_item(item, action)
                    return True
                if key == Qt.Key.Key_F2 and ke.modifiers() == Qt.KeyboardModifier.NoModifier:
                    self._activate_item(self.list_widget.currentItem(), 'edit')
                    return True
                if key == Qt.Key.Key_Escape:
                    self._clear_and_hide()
                    return True
            elif ev.type() in (
                QEvent.Type.MouseButtonPress,
                QEvent.Type.MouseButtonDblClick,  # 连点快时第二下是 DblClick，别漏掉
            ):
                # 点击输入框 = 开关：列表已展开则收起，未展开则展开。
                if self.popup.isVisible():
                    self._hide_popup()
                else:
                    # 主动 setFocus 把焦点拿回来，force_show 跳过 hasFocus 检查
                    # （MousePress 早于 FocusIn，此刻 hasFocus() 可能为 False）。
                    self.line_edit.setFocus(Qt.FocusReason.MouseFocusReason)
                    self._refresh_popup(force_show=True)
        return super().eventFilter(obj, ev)
