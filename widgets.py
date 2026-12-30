"""
通用小控件
从 main_window.py 拆分出来的不依赖 MainWindow 的控件类
"""
from html import escape
import math
import os
import time

from PyQt6.QtWidgets import (
    QAbstractButton, QApplication, QCheckBox, QComboBox, QCompleter, QLabel, QLineEdit, QProxyStyle,
    QStyle, QStyledItemDelegate, QStyleOptionButton, QStyleOptionComboBox, QStyleOptionTab,
    QStylePainter, QTabBar, QTabWidget, QToolButton, QWidget
)
from PyQt6.QtCore import QPropertyAnimation, QVariantAnimation, QEasingCurve, Qt, QTimer, QEvent, QPoint, QPointF, QRect, QRectF, QSize, QStringListModel, pyqtSignal
from PyQt6.QtGui import QColor, QMouseEvent, QPainter, QPainterPath, QPalette, QPen, QRegion

from utils import parse_search_tokens, name_matches_tokens


SIDEBAR_ACTION_SPACING = 6
SIDEBAR_ACTION_RIGHT_MARGIN = 12


class WindowNameLabel(QLabel):
    """Show the window name in a fixed slot with its full text just below."""

    display_changed = pyqtSignal()

    def __init__(self, reference_text, preferred_width=None):
        super().__init__()
        self._reference_text = reference_text
        self._switcher_width = None
        self._preferred_width = preferred_width
        self._name_tip = None
        self._hovering = False
        self._resizing = False
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._refresh_text()

    def set_reference_text(self, text):
        self._reference_text = text
        self._refresh_text()

    @property
    def has_preferred_width(self):
        return self._preferred_width is not None

    def set_switcher_width(self, width):
        if self._switcher_width != width:
            self._switcher_width = width
            self._refresh_text()

    def set_preferred_width(self, width):
        self._preferred_width = width
        self._refresh_text()

    def set_window_name(self, name):
        if self.accessibleName() != name:
            self.setAccessibleName(name)
            self._refresh_text()

    def _single_line_name(self):
        return " ".join(self.accessibleName().splitlines()).replace("\t", " ")

    def _show_name_tip(self):
        if self._resizing or not self.toolTip():
            if self._name_tip is not None:
                self._name_tip.hide()
            return
        if self._name_tip is None:
            tip = QLabel(self)
            tip.setWindowFlags(Qt.WindowType.ToolTip | Qt.WindowType.WindowTransparentForInput
                               | Qt.WindowType.NoDropShadowWindowHint)
            tip.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            tip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            tip.setTextFormat(Qt.TextFormat.PlainText)
            tip.setWordWrap(False)
            tip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            tip.setIndent(0)
            tip.setMargin(4)
            tip.setStyleSheet("color: white; background: black; font-weight: normal;"
                              " border: 1px solid white; border-radius: 0; padding: 0;")
            tip.ensurePolished()
            self._name_tip = tip
        tip = self._name_tip
        name = self._single_line_name()
        tip.setText(name)
        top = self.mapToGlobal(QPoint(self.fontMetrics().horizontalAdvance("  "), 0))
        screen = QApplication.screenAt(top) or self.screen()
        bounds = screen.availableGeometry()
        size = tip.sizeHint()
        if size.width() > bounds.width():
            margins = tip.contentsMargins()
            room = bounds.width() - margins.left() - margins.right() - 2 * tip.margin()
            tip.setText(tip.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, max(0, room)))
            size.setWidth(bounds.width())
        x = max(bounds.left(), min(top.x(), bounds.right() + 1 - size.width()))
        y = top.y() + self.height() + 2
        if y + size.height() > bounds.bottom() + 1:
            y = max(bounds.top(), top.y() - size.height() - 2)
        tip.setGeometry(QRect(QPoint(x, y), size))
        tip.show()

    def enterEvent(self, event):
        super().enterEvent(event)
        self._hovering = True
        self._show_name_tip()

    def set_resizing(self, resizing):
        self._resizing = resizing
        if self._hovering:
            self._show_name_tip()

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            # Hover is handled by the label, including when the name fits.
            event.accept()
            return True
        if event.type() in (QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.WindowDeactivate):
            self._hovering = False
            if self._name_tip is not None:
                self._name_tip.hide()
        return super().event(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, '_reference_text'):
            self._refresh_text()

    def _refresh_text(self):
        fm = self.fontMetrics()
        automatic = round(1.6 * fm.size(Qt.TextFlag.TextSingleLine, self._reference_text).width())
        width = self._preferred_width or self._switcher_width or automatic
        self.setFixedWidth(width)
        inset = fm.horizontalAdvance("  ")
        single_line = self._single_line_name()
        name = fm.elidedText(single_line, Qt.TextElideMode.ElideRight, max(0, width - 2 * inset))
        self.setText("  " + name)
        tooltip = ""
        if name != single_line:
            tooltip = f'<span style="white-space: pre">{escape(single_line)}</span>'
        self.setToolTip(tooltip)
        self.display_changed.emit()
        if self._hovering:
            self._show_name_tip()


class WindowNameResizeHandle(QWidget):
    """Resize from either the title (including its blank space) or the separator."""

    preview = pyqtSignal(int)
    committed = pyqtSignal(int)
    cancelled = pyqtSignal()

    def __init__(self, label):
        super().__init__()
        self._label = label
        self._start_x = None
        self._native_cursor = None
        self._using_native_cursor = False
        if QApplication.platformName() == 'cocoa':
            try:
                from AppKit import NSCursor
                self._native_cursor = NSCursor
            except ImportError:
                pass
        self.setFixedWidth(14)
        self.setCursor(Qt.CursorShape.SplitHCursor)
        label.setCursor(self.cursor())
        self.setMouseTracking(True)
        label.setMouseTracking(True)
        label.installEventFilter(self)
        self.installEventFilter(self)

    def _update_native_cursor(self, hovering):
        # Cocoa can keep its arrow over a non-key window even though Qt delivers
        # mouse moves to the right widget and reports SplitHCursor.
        native = self._native_cursor
        if native is None:
            return
        app_active = QApplication.applicationState() == Qt.ApplicationState.ApplicationActive
        if (hovering and not self.window().isActiveWindow()
                and app_active
                and QApplication.overrideCursor() is None and QApplication.activePopupWidget() is None
                and QApplication.activeModalWidget() is None):
            native.resizeLeftRightCursor().set()
            self._using_native_cursor = True
        elif self._using_native_cursor:
            self._using_native_cursor = False
            if (app_active and not self.window().isActiveWindow() and QApplication.overrideCursor() is None
                    and native.currentCursor() == native.resizeLeftRightCursor()):
                native.arrowCursor().set()

    def _drag_width(self, event):
        delta = round(event.globalPosition().x() - self._start_x)
        return max(48, min(self._start_width + delta, self._max_width))

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Type.Enter, QEvent.Type.MouseMove):
            self._update_native_cursor(True)
        elif kind in (QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.WindowDeactivate):
            self._update_native_cursor(False)
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self._start_x = event.globalPosition().x()
            self._start_width = self._label.width()
            # Keep the grip and color button reachable during the drag.
            window = self.window()
            self._max_width = max(self._start_width, window.width() - self._label.mapTo(window, QPoint()).x() - 64)
            self._label.set_resizing(True)
        elif self._start_x is None:
            return False
        elif kind == QEvent.Type.MouseMove:
            if not event.buttons() & Qt.MouseButton.LeftButton:
                return False
            self.preview.emit(self._drag_width(event))
        elif kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            width = self._drag_width(event)
            self._start_x = None
            if width != self._start_width:
                self.committed.emit(width)
            else:
                self.cancelled.emit()
            self._label.set_resizing(False)
        elif kind in (QEvent.Type.Hide, QEvent.Type.UngrabMouse, QEvent.Type.WindowDeactivate):
            self._start_x = None
            self.cancelled.emit()
            self._label.set_resizing(False)
            return False
        else:
            return False
        event.accept()
        return True


class SelectAllLineEdit(QLineEdit):
    """点击文字附近时自动全选的输入框；若关联了下拉框（popup_owner），
    点击文字右侧的空白区域则弹出下拉选项列表（而非全选/定位光标）。"""
    # 弹窗刚关闭后的“防抖窗口”：用于聚焦返回时不重新全选等场景（单位：秒）
    _POPUP_REOPEN_GUARD = 0.30
    # 判定“弹窗是被本次点击关掉的”所允许的时序抖动：macOS 原生抓取关闭与本控件
    # 收到 press 几乎同时发生，可能差几毫秒、先后不定，留一点容差兜住（单位：秒）
    _CLICK_CLOSE_EPS = 0.05

    def __init__(self, parent=None, popup_owner=None):
        super().__init__(parent)
        self._pending_selectall = False  # 因聚焦安排的延迟全选，可被空白点击取消
        # 关联的 QComboBox：点击空白处时用它来弹出选项列表
        self._popup_owner = popup_owner
        self._popup_hidden_at = 0.0     # 列表最近一次关闭的时间戳
        self._blank_press_at = 0.0      # 最近一次“空白区按下”的时间戳，用于精确判定开/关
        self._popup_is_visible = False  # view 的显示状态；用于覆盖 macOS popup 抓取下的焦点事件乱序
        self._filtered_view = None      # 已安装事件过滤器的 view
        if popup_owner is not None:
            self._install_popup_filter()

    def set_popup_owner(self, combo):
        self._popup_owner = combo
        self._install_popup_filter()

    def _install_popup_filter(self):
        """在下拉框的 view 上安装事件过滤器，用于记录列表的关闭时间。
        关键：装在 view（QListView，从一开始就存在、对象稳定）而不是装在
        惰性创建的弹窗容器上——经验证关闭时 view 一定会收到 Hide 事件，
        这样无论列表是被本控件、🕘 按钮还是键盘打开，都能可靠捕获关闭。"""
        owner = self._popup_owner
        if owner is None:
            return
        view = owner.view()
        if view is None or view is self._filtered_view:
            return
        view.installEventFilter(self)
        self._filtered_view = view

    def eventFilter(self, obj, event):
        if obj is self._filtered_view:
            if event.type() == QEvent.Type.Show:
                self._popup_is_visible = True
            elif event.type() == QEvent.Type.Hide:
                self._popup_is_visible = False
                self._popup_hidden_at = time.monotonic()
                self._pending_selectall = False
                self.deselect()
        return super().eventFilter(obj, event)

    def _popup_visible(self) -> bool:
        owner = self._popup_owner
        if owner is None:
            return False
        view = owner.view()
        return self._popup_is_visible or (view is not None and view.isVisible())

    def _recently_hidden(self) -> bool:
        return (time.monotonic() - self._popup_hidden_at) < self._POPUP_REOPEN_GUARD

    def _apply_pending_selectall(self):
        if self._pending_selectall:
            self._pending_selectall = False
            self.selectAll()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if self._popup_owner is not None and (self._popup_visible() or self._recently_hidden()):
            self._pending_selectall = False
            self.deselect()
            return
        reason = event.reason()
        # 只有“真正想编辑”的获得焦点才自动全选：鼠标点击、键盘 Tab / 快捷键切入。
        # 而“弹窗关闭后焦点返回、窗口重新激活”等原因绝不全选——否则会在关闭下拉
        # 列表时把刚清空的选区又选回来，造成选中内容闪一下再消失。
        # 注意：鼠标点击时这里先“安排”全选并延迟执行；若随后的 mousePressEvent
        # 判定点的是空白区（意图开下拉而非编辑），会把它取消掉。
        if reason in (
            Qt.FocusReason.MouseFocusReason,
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
            Qt.FocusReason.ShortcutFocusReason,
        ):
            self._pending_selectall = True
            QTimer.singleShot(0, self._apply_pending_selectall)

    def _click_in_blank_area(self, x: float) -> bool:
        """判断点击横坐标是否落在文字右侧的空白区域。
        空文本时整行都视为“文字区”，避免一进来就误弹列表。"""
        text = self.text()
        if not text:
            return False
        # 文字左起点：内容区左边距 + Qt 内部水平边距(约 2px)
        left = self.contentsRect().left() + 2
        text_right = left + self.fontMetrics().horizontalAdvance(text)
        # 留一点容差，靠近文字尾部仍按“选中”处理
        return x > text_right + 6

    def _is_blank_click(self, event) -> bool:
        return (self._popup_owner is not None
                and event.button() == Qt.MouseButton.LeftButton
                and self._click_in_blank_area(event.position().x()))

    def mousePressEvent(self, event):
        # 点击右侧空白区域：仅吞掉按下事件、取消聚焦全选；真正的开/关全部推迟到
        # 松开后再做。绝不在 press 里读状态来决定开/关——macOS 上弹窗的鼠标抓取
        # 可能在事件送达本控件前就把列表关掉，导致 press 期的判断不可靠。
        if self._is_blank_click(event):
            self._pending_selectall = False  # 意图是开下拉，不该全选/不该闪烁
            self._blank_press_at = time.monotonic()  # 记下本次按下时刻，供 toggle 精确判定
            event.accept()
            return
        # 点在文字区域：交给基类处理（定位光标/起始选择），首次聚焦时的全选由
        # focusInEvent 安排的延迟全选负责，覆盖掉基类的光标定位。
        super().mousePressEvent(event)

    def note_external_press(self):
        """供 🕘 按钮等外部控件在“按下”时调用：补记一次按下时刻，使外部触发与
        输入框空白点击共用同一套精确的开/关判定（关键是要在原生抓取关闭弹窗的
        同一时刻附近记下，故接到按钮的 pressed 而非 clicked）。"""
        self._blank_press_at = time.monotonic()

    def toggle_popup(self):
        """做“恰好一次”的开/关历史下拉列表：
          - 列表此刻仍显示 → 关闭它；
          - 列表此刻不可见，但它是被“本次点击”关掉的（Hide 时间不早于本次按下，
            即 macOS 原生抓取在这次点击里把它关了）→ 什么都不做，避免反弹重开；
          - 否则（列表本就关着、且不是被这次点击关的）→ 打开它。
        关键：用“本次点击的按下时刻”而非“距上次关闭的固定时间窗”来判定，
        否则关闭后很快再点空白想打开时，会被固定防抖窗误挡（表现为“有时弹有时不弹”）。
        输入框空白点击与 🕘 按钮共用此方法。"""
        owner = self._popup_owner
        if owner is None:
            return
        if self._popup_visible():
            owner.hidePopup()
            return
        closed_by_this_click = (
            self._popup_hidden_at >= self._blank_press_at - self._CLICK_CLOSE_EPS
        )
        if not closed_by_this_click:
            self._install_popup_filter()
            owner.showPopup()

    def mouseReleaseEvent(self, event):
        if self._is_blank_click(event):
            event.accept()
            # 推迟到事件循环空闲再切换：此时按下的隐式抓取已释放、弹窗抓取若要关闭
            # 列表也已完成，弹窗可见性此刻是稳定且可信的。
            QTimer.singleShot(0, self.toggle_popup)
            return
        super().mouseReleaseEvent(event)


class MultiKeywordCompleter(QCompleter):
    """多关键词（空格分隔、AND 子串、大小写不敏感）补全。

    与文件 quick-open 一致：输入 "llm train" 命中同时含 "llm" 和 "train" 的候选
    （如 .../zhiyuan_llm_8_gpu_machine_model_training）。用于目录历史输入框，让
    用户不用记前缀、敲几个词就能快速跳到某个历史目录。

    实现：UnfilteredPopupCompletion + 在 splitPath 里按当前输入重建候选列表，
    弹窗即显示过滤后的全部匹配（Qt 自身不再做前缀过滤）。
    """

    submitted = pyqtSignal(str)

    def __init__(self, items=None, parent=None):
        super().__init__(parent)
        self._navigation_used = False
        self._all = list(items or [])
        self._model = QStringListModel(self._all, self)
        self.setModel(self._model)
        self.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)

    def set_items(self, items):
        self._all = list(items or [])

    def eventFilter(self, obj, event):
        if obj is self.popup() and event.type() == QEvent.Type.Show:
            self._navigation_used = False
        if (event.type() == QEvent.Type.KeyPress and self.popup().isVisible()
                and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down,
                                    Qt.Key.Key_PageUp, Qt.Key.Key_PageDown)):
            self._navigation_used = True
        if (obj is self.popup() and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)):
            # QCompleter 的默认回车处理会先向编辑框转发 Return，再填入候选；
            # QComboBox 的 returnPressed 槽因此可能拿到旧文本。先解析用户确认的
            # 值，再关闭弹窗、一次性提交，避免重建历史时打断 Qt 的补全过程。
            widget = self.widget()
            if isinstance(widget, QComboBox):
                text = widget.currentText()
            elif isinstance(widget, QLineEdit):
                text = widget.text()
            else:
                return super().eventFilter(obj, event)
            index = self.popup().currentIndex()
            # Qt 会默认把第一条候选设为 currentIndex；输入完整目录时不能因此
            # 被替换成它的某个历史子目录。只有主动导航候选才优先采用选中项。
            typed = text.strip()
            is_path = ('/' in typed or '\\' in typed or typed.startswith('~')
                       or os.path.isdir(os.path.expanduser(typed)))
            if index.isValid() and (self._navigation_used or not is_path):
                text = index.data(Qt.ItemDataRole.EditRole)
            self.popup().hide()
            self.submitted.emit(text)
            event.accept()
            return True
        return super().eventFilter(obj, event)

    def splitPath(self, path):
        self._navigation_used = False
        tokens = parse_search_tokens(path or "")
        if tokens:
            filtered = [s for s in self._all if name_matches_tokens(s, tokens)]
        else:
            filtered = list(self._all)
        self._model.setStringList(filtered)
        return [path or ""]



class _NoPopupFlashStyle(QProxyStyle):
    """把 SH_Menu_FlashTriggeredItem 关掉的代理样式（其余全部透传给平台样式）。

    QComboBox::hidePopup 若查到该提示为真（macOS 样式默认为真），关闭列表前会先
    “去掉选中高亮 → 等 60ms → 重新高亮 → 等 20ms → 才真正隐藏”，这是模仿原生菜单
    的“选中项闪一下”效果。但我们的下拉用的是 QSS 定制的列表弹窗，闪烁在这里只表现
    为：点空白处关闭时蓝色高亮条灭一下、亮一下，然后列表才消失，看起来像坏了。
    """

    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.StyleHint.SH_Menu_FlashTriggeredItem:
            return 0
        return super().styleHint(hint, option, widget, returnData)


_no_popup_flash_style = None


def suppress_popup_flash(widget):
    """关闭菜单或下拉列表的选中项闪烁。

    实现是给控件挂一个共享的 _NoPopupFlashStyle（不带 base 的 QProxyStyle 会自己
    创建一份平台默认样式，与应用当前样式一致）。设置了样式表时 Qt 会自动用
    QStyleSheetStyle 包住它，QSS 外观不受影响（已用 grab() 逐像素比对验证）。
    """
    global _no_popup_flash_style
    style = _no_popup_flash_style
    if style is not None:
        try:
            from PyQt6 import sip
            if sip.isdeleted(style):
                style = None
        except ImportError:
            pass
    if style is None:
        style = _no_popup_flash_style = _NoPopupFlashStyle()
        app = QApplication.instance()
        if app is not None:
            # 生命周期跟随 QApplication，避免被 Python GC 提前回收
            style.setParent(app)
    widget.setStyle(style)


class QuietPopupComboBox(QComboBox):
    """关闭 popup 时不让列表当前项做最后一次高亮重绘（消失瞬间蓝色高亮条闪烁）。

    实现：进入 hidePopup 时冻结列表 view 的重绘（setUpdatesEnabled(False)）并保持
    冻结，由下次 showPopup 在重新显示前恢复（setUpdatesEnabled(True)）。另外挂
    suppress_popup_flash：macOS 样式的“选中项闪烁”会把真正隐藏推迟 80ms，即使冻结
    了重绘，列表也会在点击后停留一会儿才消失。

    关键：绝不在 hidePopup 里用 QTimer.singleShot 提前恢复更新——macOS 上原生弹窗
    隐藏是异步的，列表窗口可能还在屏上停留一帧；而 setUpdatesEnabled(True) 会隐式
    触发一次 update() 重绘（已实测验证），于是会在“列表即将消失”那一刻把蓝色高亮
    重绘出来，随后窗口才真正隐藏 = 蓝条闪一下。隐藏期间保持冻结、靠 showPopup 恢复，
    此时 view 仍处于隐藏态，重新启用更新不会产生可见重绘。

    另：绝不能在 hidePopup 里清空 view 的当前项/选区——鼠标点选某一项时，Qt 的弹窗
    容器正是在 hidePopup 过程中读取 view 的当前项来提交选择；若提前清空，combo 会以
    无效索引提交（currentIndex 变 -1），导致选中的路径丢失、输入框被清空。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        suppress_popup_flash(self)

    def showPopup(self):
        view = self.view()
        if view is not None:
            view.setUpdatesEnabled(True)
        super().showPopup()

    def hidePopup(self):
        view = self.view()
        if view is not None:
            view.setUpdatesEnabled(False)
        super().hidePopup()


class CenteredComboBox(QComboBox):
    """显示文本居中的 QComboBox。
    策略：让 Qt 样式先绘制无文本的 combo（边框、背景、下拉箭头等），
    再在整个可见按钮区域居中绘制当前文本，避免默认左对齐文本参与绘制。"""

    # 下拉三角颜色：由 _apply_theme 按主题下发（以前写死 #cfd6ff，浅色主题下几乎看不见）
    _arrow_color = "#cfd6ff"

    def set_arrow_color(self, color: str):
        if color and color != self._arrow_color:
            self._arrow_color = color
            self.update()

    def arrow_color(self) -> str:
        return self._arrow_color

    def __init__(self, parent=None, *, match_popup_width=False):
        super().__init__(parent)
        self._match_popup_width = match_popup_width
        # 强制使用 Qt 可定制的下拉弹窗：否则 macOS 会用原生 NSMenu，
        # 带勾选标记、定位偏移且无法被 stylesheet 美化（弹窗显得错位、难看）。
        self.setItemDelegate(QStyledItemDelegate(self))
        self.view().setTextElideMode(Qt.TextElideMode.ElideNone)
        self.view().setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._minimum_popup_width = 0
        # 点空白处关闭时不做“高亮灭一下亮一下再消失”的闪烁（macOS 样式默认行为）
        suppress_popup_flash(self)

    def setMinimumPopupWidth(self, width: int):
        self._minimum_popup_width = max(0, width)

    def _popup_width(self) -> int:
        view = self.view()
        content_width = view.sizeHintForColumn(0) if view is not None else 0
        # The list view needs room for the combo frame, delegate padding and the
        # current-item marker area. Without this, short popups elide "English".
        return max(self._minimum_popup_width, content_width + 12)

    def showPopup(self):
        view = self.view()
        if self._match_popup_width:
            popup_width = self.width()
            screen = self.screen()
            if screen is not None:
                popup_width = min(popup_width, screen.availableGeometry().width())
            view.window().setFixedWidth(popup_width)
            view.setTextElideMode(Qt.TextElideMode.ElideRight)
        else:
            popup_width = self._popup_width()
            view.setMinimumWidth(popup_width)
            view.setTextElideMode(Qt.TextElideMode.ElideNone)

        super().showPopup()
        # 修正弹窗水平位置：当 combo 不在其父容器最左侧时（例如前面有 "Language:" 标签），
        # Qt 会把弹窗对齐到容器左边而非 combo 左边，导致弹窗向左错位。
        # 这里把弹窗左边强制对齐到 combo 左边，并做屏幕边界钳制。
        view = self.view()
        container = view.parentWidget() if view is not None else None
        if container is None:
            return
        container.resize(max(container.width(), popup_width), container.height())
        combo_left = self.mapToGlobal(QPoint(0, 0)).x()
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            combo_left = min(combo_left, avail.right() - container.width() + 1)
            combo_left = max(combo_left, avail.left())
        geo = container.geometry()
        if geo.x() != combo_left:
            container.move(combo_left, geo.y())

    def addItem(self, *args):
        super().addItem(*args)
        self._center_item(self.count() - 1)

    def insertItem(self, index, *args):
        super().insertItem(index, *args)
        self._center_item(index)

    def _center_item(self, index: int):
        if index >= 0:
            self.setItemData(
                index,
                Qt.AlignmentFlag.AlignCenter,
                Qt.ItemDataRole.TextAlignmentRole,
            )

    def paintEvent(self, event):
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        text = opt.currentText
        opt.currentText = ""

        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, opt)

        # 用样式按 stylesheet(margin/border/padding/箭头宽度)算出的子区域来定位，
        # 避免手算 rect.right() 时忽略 margin-right 导致三角顶到/越出控件右边框。
        style = self.style()
        text_rect = style.subControlRect(
            QStyle.ComplexControl.CC_ComboBox, opt,
            QStyle.SubControl.SC_ComboBoxEditField, self)
        arrow_rect = style.subControlRect(
            QStyle.ComplexControl.CC_ComboBox, opt,
            QStyle.SubControl.SC_ComboBoxArrow, self)
        painter.setPen(self.palette().color(QPalette.ColorRole.Text))
        painter.setFont(self.font())
        # 文本超出可用宽度时用「…」省略，否则居中绘制会把首尾都截掉（如 "Midnight Black"
        # 变成 "idnight Blac"）。先按文字区宽度做右省略，再居中。
        elided = painter.fontMetrics().elidedText(
            text, Qt.TextElideMode.ElideRight, text_rect.width()
        )
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, elided)

        # 手绘一个简洁的下拉三角，居中于样式给出的箭头区域
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = arrow_rect.center().x()
        cy = arrow_rect.center().y() + 1
        half_w = 4.0
        height = 4.0
        path = QPainterPath()
        path.moveTo(cx - half_w, cy - height / 2)
        path.lineTo(cx + half_w, cy - height / 2)
        path.lineTo(cx, cy + height / 2)
        path.closeSubpath()
        painter.fillPath(path, QColor(self._arrow_color))


class LanguageComboBox(CenteredComboBox):
    """Show a clickable down arrow while more languages are below the viewport."""

    def __init__(self, parent=None):
        super().__init__(parent)
        view = self.view()
        viewport = view.viewport()
        self._more_button = QToolButton(viewport)
        self._more_button.setArrowType(Qt.ArrowType.DownArrow)
        self._more_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._more_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._more_button.hide()
        bar = view.verticalScrollBar()
        self._more_button.clicked.connect(
            lambda: bar.triggerAction(bar.SliderAction.SliderPageStepAdd))
        bar.rangeChanged.connect(self._update_scroll_hint)
        bar.valueChanged.connect(self._update_scroll_hint)
        viewport.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show) and obj is self.view().viewport():
            self._update_scroll_hint()
        return super().eventFilter(obj, event)

    def showPopup(self):
        label = QApplication.translate("QScrollBar", "Scroll down")
        self._more_button.setAccessibleName(label)
        self._more_button.setToolTip(label)
        super().showPopup()
        self._update_scroll_hint()

    def _update_scroll_hint(self):
        view = self.view()
        viewport = view.viewport()
        bar = view.verticalScrollBar()
        button = self._more_button
        size = min(button.sizeHint().height(), viewport.height())
        button.setGeometry(viewport.width() - size, viewport.height() - size, size, size)
        button.setVisible(bar.value() < bar.maximum())
        button.raise_()


class InlineRenameEdit(QLineEdit):
    """就地重命名用的小输入框：回车/失焦提交，Esc 取消。"""

    committed = pyqtSignal(str)   # 提交，参数为输入文本
    cancelled = pyqtSignal()      # 取消（Esc）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._done = False
        self.returnPressed.connect(self._commit)

    def _commit(self):
        if self._done:
            return
        self._done = True
        self.committed.emit(self.text())

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if not self._done:
                self._done = True
                self.cancelled.emit()
            return
        super().keyPressEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        # 补全下拉弹出时焦点会短暂离开输入框：那不是"用户点了别处"，别提交
        if event.reason() == Qt.FocusReason.PopupFocusReason:
            return
        self._commit()


class DetachableTabBar(QTabBar):
    """可拖拽分离的标签栏"""

    tab_detach_requested = pyqtSignal(int, QPoint)  # 发送要分离的tab索引和全局坐标
    tab_rename_requested = pyqtSignal(int)          # 双击某个 tab 请求就地重命名

    def __init__(self, parent=None):
        super().__init__(parent)
        self._drag_start_pos = None
        self._drag_tab_index = -1
        self._pressed_page = None
        self._is_dragging = False
        self._original_cursor = None

        self.badge_color = None
        self.output_tabs = None
        self._pulse_region = QRegion()
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(80)
        self._pulse_timer.timeout.connect(self._update_output_dots)

    def sizeHint(self):
        size = super().sizeHint()
        tabs = self.parentWidget()
        if self.count() == 0 and isinstance(tabs, QTabWidget):
            # Qt clips the corner widget to the height of the empty tab bar.
            corner = tabs.cornerWidget()
            if corner is not None:
                return size.expandedTo(QSize(1, corner.sizeHint().height()))
        return size

    def output_changed(self, has_output):
        if not has_output:
            self._pulse_timer.stop()
        self.update()

    def _update_output_dots(self):
        if not self.isVisible() or self.window().isMinimized():
            self._pulse_timer.stop()
        else:
            self.update(self._pulse_region)

    def hideEvent(self, event):
        self._pulse_timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        region = QRegion()
        if self.output_tabs and not self.window().isMinimized():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            color = QColor('#94a3b8')
            color.setAlphaF(0.72 + 0.28 * math.cos(math.pi * time.monotonic()))
            painter.setPen(Qt.PenStyle.NoPen)
            output = set(self.output_tabs())
            viewport = self.rect()
            for idx in range(self.count()):
                tab = self.tabRect(idx)
                if not viewport.intersects(tab):
                    continue
                badge = self.badge_color(idx) if self.badge_color else None
                pulse = idx in output and idx != self.currentIndex() and not badge
                if not self.isTabVisible(idx) or not (badge or pulse):
                    continue
                option = QStyleOptionTab()
                self.initStyleOption(option, idx)
                label = self.style().subElementRect(QStyle.SubElement.SE_TabBarTabText, option, self)
                diameter = 6
                # Qt centers the already-elided caption inside the label rectangle.
                # The remaining space changes with the last character that fits.
                metrics = option.fontMetrics
                caption = metrics.size(Qt.TextFlag.TextShowMnemonic, option.text)
                leading = max(0, (label.width() - caption.width()) // 2)
                visible = option.text.lstrip()
                leading += metrics.horizontalAdvance(option.text[:len(option.text) - len(visible)])
                # A single ampersand introduces a mnemonic, a doubled one paints &.
                if visible.startswith("&"):
                    visible = visible[1:]
                bearing = metrics.tightBoundingRect(visible[:1]).left() if visible else 0
                text_start = label.left() + leading + bearing
                # The persistence pin occupies the space before the caption.
                # Keep alerts inside the tab's 18 px leading padding.
                if not option.icon.isNull():
                    text_start = min(text_start, tab.left() + 18)
                gap = max(0.0, (text_start - tab.left() - diameter) / 2)
                dot = QRectF(tab.left() + gap, tab.center().y(), diameter, diameter)
                bounds = dot.toAlignedRect()
                if self.rect().contains(bounds):
                    painter.setBrush(QColor(badge) if badge else color)
                    painter.drawEllipse(dot)
                if pulse and self.rect().contains(bounds):
                    region |= QRegion(bounds.adjusted(-1, -1, 1, 1))
            painter.end()
        self._pulse_region = region
        if region.isEmpty():
            self._pulse_timer.stop()
        elif not self._pulse_timer.isActive():
            self._pulse_timer.start()

    def mouseDoubleClickEvent(self, event):
        # 双击标签 → 就地重命名（双击空白处不处理）
        if event.button() == Qt.MouseButton.LeftButton:
            idx = self.tabAt(event.pos())
            if idx >= 0:
                self._reset_drag_state()
                self.tab_rename_requested.emit(idx)
                return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.globalPosition().toPoint()
            self._drag_tab_index = self.tabAt(event.pos())
            tabs = self.parentWidget()
            idx = self._drag_tab_index
            self._pressed_page = (tabs.widget(idx) if isinstance(tabs, QTabWidget)
                                  and idx >= 0 and self.isTabEnabled(idx) else None)
            self._original_cursor = self.cursor()
        super().mousePressEvent(event)
        if self.currentIndex() == self._drag_tab_index:
            self._pressed_page = None  # Styles that already selected on press.

    def mouseMoveEvent(self, event):
        if self._drag_start_pos is None or self._drag_tab_index < 0:
            super().mouseMoveEvent(event)
            return
        # 任何方向拖过起拖距离就进入影子拖拽（见 _begin_tab_drag）：左右排序、
        # 拖到别的窗口、拆成新窗口、并入分屏全走这一套——以前左右拖交给 QTabBar
        # 自带的「可移动标签」，它截一张不带关闭按钮、右侧被裁掉的标签图跟手滑，
        # 原位还空出一段，和影子拖拽两套外观。
        diff = event.globalPosition().toPoint() - self._drag_start_pos
        if diff.manhattanLength() >= QApplication.startDragDistance():
            self._is_dragging = True
            global_pos = self.mapToGlobal(event.pos())
            index = self._drag_tab_index
            self._reset_drag_state()
            self.tab_detach_requested.emit(index, global_pos)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        # macOS selects on release. A title resize or slight pointer drift
        # across the bottom edge can put the release outside the original tab.
        page, idx = self._pressed_page, self._drag_tab_index
        tabs = self.parentWidget()
        click = (page is not None and event.button() == Qt.MouseButton.LeftButton
                 and (event.globalPosition().toPoint() - self._drag_start_pos).manhattanLength()
                 < QApplication.startDragDistance())
        self._reset_drag_state()
        if page is not None and (not isinstance(tabs, QTabWidget) or tabs.widget(idx) is not page):
            # Clear Qt's pressed state without activating a replacement at the same index.
            super().mouseReleaseEvent(QMouseEvent(
                event.type(), QPointF(-1, -1), event.globalPosition(), event.button(),
                event.buttons(), event.modifiers(), event.pointingDevice()))
            return
        super().mouseReleaseEvent(event)
        if (click and self.currentIndex() != idx and tabs.widget(idx) is page
                and self.isTabEnabled(idx) and self.isTabVisible(idx)):
            self.setCurrentIndex(idx)

    def _reset_drag_state(self):
        self._drag_start_pos = None
        self._drag_tab_index = -1
        self._pressed_page = None
        self._is_dragging = False
        if self._original_cursor:
            self.setCursor(self._original_cursor)
            self._original_cursor = None


class TabCloseButton(QAbstractButton):
    """标签页右侧的关闭按钮：矢量画的细 ×，平时灰色，悬停才浮出红色圆底。

    以前是 20×20 的红色实心圆 + 字符「×」（靠 emoji 字体渲染，位置飘），而且
    贴着标签右边缘、看上去被挤出标签外。现在控件右侧自带 RIGHT_GUTTER 的空白，
    × 离标签边缘有呼吸感；本身就是 setTabButton 的那个控件（关闭逻辑靠
    sender() is tabButton 识别，不能再包一层容器）。
    """

    DIAMETER = 16
    RIGHT_GUTTER = 6
    # QTabBar 把按钮在整个标签框里垂直居中，而标题文字受 margin-top/padding
    # 影响落得偏低：× 在控件内下移这么多，才与标题文字对齐
    Y_NUDGE = 3

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(self.DIAMETER + 2 + self.RIGHT_GUTTER,
                          self.DIAMETER + 2 + 2 * self.Y_NUDGE)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._x = QColor('#888888')
        self._hover_bg = QColor('#e74c3c')
        self._hover_x = QColor('#ffffff')

    def set_theme(self, theme: dict):
        """按主题取色：× 用次要文字色，悬停圆底用危险色、× 变白。"""
        self._x = QColor(theme.get('text_dim', '#888888'))
        self._hover_bg = QColor(theme.get('danger', '#e74c3c'))
        self._hover_x = QColor('#ffffff')
        self.update()

    def sizeHint(self):
        return self.size()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        d = self.DIAMETER
        circle = QRectF(1, (self.height() - d) / 2 + self.Y_NUDGE, d, d)
        hovered = self.underMouse() or self.isDown()
        if hovered:
            bg = QColor(self._hover_bg)
            if self.isDown():
                bg = bg.darker(115)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawEllipse(circle)
        pen = QPen(self._hover_x if hovered else self._x, 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        c = circle.center()
        r = 3.6
        p.drawLine(QPointF(c.x() - r, c.y() - r), QPointF(c.x() + r, c.y() + r))
        p.drawLine(QPointF(c.x() - r, c.y() + r), QPointF(c.x() + r, c.y() - r))
        p.end()


class DropHintOverlay(QWidget):
    """拖标签 / 窗格时，落点上的高亮提示（自绘，替代原来的半透明蓝块 + 方框）。

    三种样子：
    - 'strip'：标签栏落点。追加到末尾时，在最后一个标签右边画一个「标签占位」
      （和真标签同形状、淡色填充、写着被拖标签的标题——松手它就出现在这儿）；
      插到两个标签之间时，只在标签缝里画一根细插入线。标签栏本身不染色。
    - 'area'：分屏 / 窗格落区——内缩的圆角区域，淡色填充 + 细边。
    - 'page'：落在别的窗口内容区——同 'area'，正中再加一个说明胶囊（label）。
    对鼠标透明，只负责画。
    """

    def __init__(self, parent, accent: str = '#667eea', text: str = '#ffffff'):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._accent = QColor(accent)
        self._text = QColor(text)
        self._mode = 'area'
        self._caret_x = None
        self._slot = None         # QRectF：末尾的「标签占位」
        self._slot_title = ''
        self._slot_font = None
        self._text_dim = QColor(text)

        self._last_mode = None
        self._slide = QPropertyAnimation(self, b'geometry', self)
        self._slide.setDuration(110)
        self._slide.setEasingCurve(QEasingCurve.Type.OutCubic)

    def place(self, rect):
        self._slide.stop()
        if self.isVisible() and self._mode == 'area' and self._last_mode == 'area':
            self._slide.setStartValue(self.geometry())
            self._slide.setEndValue(rect)
            self._slide.start()
        else:
            self.setGeometry(rect)
        self._last_mode = self._mode

    def set_colors(self, accent: str, text: str = '#ffffff'):
        self._accent = QColor(accent)
        self._text = QColor(text)
        self.update()

    def set_mode(self, mode: str, label: str = ''):
        self._mode = mode
        self._label = label
        if mode != 'strip':
            self._caret_x = None
            self._slot = None
        self.update()

    def set_caret_x(self, x):
        """两标签之间的插入线横坐标（本控件坐标）；设了就不画末尾占位。"""
        if x != self._caret_x or self._slot is not None:
            self._caret_x = x
            self._slot = None
            self.update()

    def set_slot(self, rect, title: str = '', font=None, text_color=None, tab_bg=None):
        """末尾「标签占位」（本控件坐标的 QRectF）；设了就不画插入线。
        text_color：占位里标题 / × 的颜色（次要文字色）；tab_bg：未选中标签的底色。"""
        self._slot = rect
        self._slot_title = title
        self._slot_font = font
        if text_color is not None:
            self._text_dim = QColor(text_color)
        self._slot_bg = QColor(tab_bg) if tab_bg else None
        self._caret_x = None
        self.update()

    def _tint(self, alpha):
        c = QColor(self._accent)
        c.setAlpha(alpha)
        return c

    def _paint_slot(self, p):
        """末尾的标签占位：长得就像一个未选中的真标签（上圆角、无描边），底色里
        掺一点强调色，顶边一条强调色线，标题 + 淡 ×——「松手它就在这儿」。"""
        r = QRectF(self._slot)
        rad = 7.0
        path = QPainterPath()
        path.moveTo(r.left(), r.bottom() + 1)
        path.lineTo(r.left(), r.top() + rad)
        path.quadTo(r.left(), r.top(), r.left() + rad, r.top())
        path.lineTo(r.right() - rad, r.top())
        path.quadTo(r.right(), r.top(), r.right(), r.top() + rad)
        path.lineTo(r.right(), r.bottom() + 1)
        path.closeSubpath()
        base = QColor(self._slot_bg) if getattr(self, '_slot_bg', None) else QColor(self._accent)
        a = self._accent
        mix = 0.22
        fill = QColor(int(base.red() * (1 - mix) + a.red() * mix),
                      int(base.green() * (1 - mix) + a.green() * mix),
                      int(base.blue() * (1 - mix) + a.blue() * mix), 235)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fill)
        p.drawPath(path)
        # 顶边强调色线：沿着圆角裁出来，和选中标签的 border-top 一个样子
        p.save()
        p.setClipPath(path)
        p.fillRect(QRectF(r.left(), r.top(), r.width(), 2), self._accent)
        p.restore()
        # × 的位置与 TabCloseButton 一致（右侧留白 6，直径 16）
        x_c = r.right() - TabCloseButton.RIGHT_GUTTER - TabCloseButton.DIAMETER / 2
        y_c = r.center().y() + 1
        if self._slot_title:
            from PyQt6.QtGui import QFontMetrics
            font = self._slot_font or self.font()
            fm = QFontMetrics(font)
            text_r = QRectF(r.left() + 14, r.top() + 2, x_c - 12 - (r.left() + 14), r.height() - 2)
            c = QColor(self._text_dim)
            p.setPen(c)
            p.setFont(font)
            p.drawText(text_r, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                       fm.elidedText(self._slot_title, Qt.TextElideMode.ElideRight,
                                     int(text_r.width())))
        xc = QColor(self._text_dim)
        xc.setAlpha(150)
        pen = QPen(xc, 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        k = 3.6
        p.drawLine(QPointF(x_c - k, y_c - k), QPointF(x_c + k, y_c + k))
        p.drawLine(QPointF(x_c - k, y_c + k), QPointF(x_c + k, y_c - k))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        if self._mode == 'strip':
            if self._slot is not None:
                self._paint_slot(p)
            elif self._caret_x is not None:
                x = max(2.0, min(r.width() - 2.0, float(self._caret_x)))
                top, bottom = r.top() + 7, r.bottom() - 5
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(self._accent)
                p.drawRoundedRect(QRectF(x - 1, top, 2, bottom - top), 1, 1)
            p.end()
            return
        area = r.adjusted(6, 6, -6, -6)
        if self._mode == 'outline':
            p.setPen(QPen(self._tint(200), 1.5, Qt.PenStyle.DashLine))
            p.drawRoundedRect(r.adjusted(2, 2, -2, -2), 6, 6)
            p.end()
            return
        p.setBrush(self._tint(38))
        p.setPen(QPen(self._tint(200), 1.5))
        p.drawRoundedRect(area, 10, 10)
        if getattr(self, 'divider', None):
            axis, before = self.divider
            p.setPen(QPen(self._accent, 3))
            if axis == Qt.Orientation.Horizontal:
                x = r.right() - 2 if before else 2
                p.drawLine(QPointF(x, 0), QPointF(x, r.height()))
            else:
                y = r.bottom() - 2 if before else 2
                p.drawLine(QPointF(0, y), QPointF(r.width(), y))
        if self._label and area.width() >= 65 and area.height() >= 36:
            from PyQt6.QtGui import QFont, QFontMetrics
            font = QFont(self.font())
            font.setPixelSize(13)
            font.setWeight(QFont.Weight.DemiBold)
            fm = QFontMetrics(font)
            label = fm.elidedText(self._label, Qt.TextElideMode.ElideRight, int(area.width()) - 40)
            w = fm.horizontalAdvance(label) + 32
            h = fm.height() + 16
            pill = QRectF(area.center().x() - w / 2, area.center().y() - h / 2, w, h)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._accent)
            p.drawRoundedRect(pill, h / 2, h / 2)
            p.setPen(self._text)
            p.setFont(font)
            p.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), label)
        p.end()


class TabDragPreview(QWidget):
    """拖标签 / 窗格 / 导航条目时跟着光标的「迷你窗口」。

    做成一个小窗口的样子，一眼就知道拖的是窗口：标题栏（红黄绿三个圆点 +
    窗口色圆点 + 省略号截断的标题）+ 窗口内容缩略图（没有缩略图时画几行
    占位的文字线）。按主题配色，圆角、细描边、柔和阴影。
    独立置顶无边框小窗、对鼠标透明、不抢焦点；落在光标右下方，
    命中检测前先让开光标，避免上一帧的拖影遮住落点。
    """

    _settling = {}
    SHADOW = 12          # 四周给阴影留的透明边
    RADIUS = 8
    CURSOR_OFFSET = QPoint(14, 10)   # 迷你窗口左上角相对光标的位置
    WIDTH = 300          # 迷你窗口宽度
    TITLE_H = 24         # 标题栏高度
    MAX_BODY_H = 170
    DEFAULT_BODY_H = 120
    MAX_TEXT_W = 300     # 标题文字截断宽度上限（实际还受 WIDTH 限制）

    def __init__(self, title: str, theme: dict = None, dot_color: str = None,
                 thumbnail=None):
        super().__init__(None, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        th = theme or {}
        self._body_bg = QColor(th.get('bg_dark', '#1a1a2e'))
        self._title_bg = QColor(th.get('bg_light', '#2d2d44'))
        self._fg = QColor(th.get('text', '#eaeaea'))
        self._dim = QColor(th.get('text_dim', '#888888'))
        self._accent = QColor(th.get('accent', '#667eea'))
        self._dot = QColor(dot_color) if dot_color else QColor(self._accent)
        self._thumb = thumbnail if thumbnail is not None and not thumbnail.isNull() else None

        from PyQt6.QtGui import QFont, QFontMetrics
        font = QFont(self.font())
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.DemiBold)
        self._font = font
        # 标题可用宽度：扣掉三色圆点区（~52）+ 窗口色圆点（~14）+ 右边距
        text_room = min(self.MAX_TEXT_W, self.WIDTH - 52 - 14 - 10)
        self._title = QFontMetrics(font).elidedText(
            title or '', Qt.TextElideMode.ElideMiddle, text_room)

        if self._thumb is not None:
            dpr = self._thumb.devicePixelRatio() or 1.0
            tw = self._thumb.width() / dpr
            th_ = self._thumb.height() / dpr
            body_h = int(th_ * self.WIDTH / max(1.0, tw))
            self._body_h = max(60, min(self.MAX_BODY_H, body_h))
        else:
            self._body_h = self.DEFAULT_BODY_H
        self._card_w = self.WIDTH
        self._card_h = self.TITLE_H + self._body_h
        m = self.SHADOW
        self.resize(self._card_w + 2 * m, self._card_h + 2 * m)

        self._details = ''
        self._action = ''
        self._scale = 1.0
        self._base_size = self.size()
        self.cancel_drag = None
        self.release_point = None
        self.release_modifiers = None
        self._opacity = 1.
        self._fade = QVariantAnimation(self)
        self._fade.valueChanged.connect(self._animate_card)
        self._destination = None
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput)

    def watch_drag(self, cancel, details):
        self.cancel_drag = cancel
        self._details = details
        self._base_size.setHeight(self._base_size.height() + 46)
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, obj, event):
        kind = event.type()
        if self.cancel_drag is not None:
            if kind in (QEvent.Type.KeyPress, QEvent.Type.ShortcutOverride) and event.key() == Qt.Key.Key_Escape:
                event.accept()
                if kind == QEvent.Type.KeyPress:
                    self.cancel_drag()
                return True
            if kind == QEvent.Type.ApplicationDeactivate:
                self.cancel_drag()
            elif kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                self.release_point = event.globalPosition().toPoint()
                self.release_modifiers = event.modifiers()
        return False

    def show_drag(self):
        self._opacity = .35
        self._fade.setStartValue(.35)
        self._fade.setEndValue(1.)
        self._fade.setDuration(110)
        self.show()
        self._fade.start()

    def _animate_card(self, value):
        if self._destination is None:
            self._opacity = value
        else:
            self._opacity = 1. - value
            self._scale = self._start_scale * (1. - .8 * value)
            self.resize(self._base_size * self._scale)
            center = self._start_center + (self._destination - self._start_center) * value
            self.move(center - self.rect().center())
        self.update()

    def settle(self, destination):
        self._fade.stop()
        # Hold the Python wrapper until Qt processes DeferredDelete on the
        # GUI thread. This also covers Escape before the first visible frame.
        token = object()
        self._settling[token] = self

        def release():
            TabDragPreview._settling.pop(token, None)

        self.destroyed.connect(release)
        if not self.isVisible() or destination is None:
            self.hide()
            self.deleteLater()
            return
        self._start_scale = self._scale
        self._start_center = self.geometry().center()
        self._destination = destination
        self._fade.setStartValue(0.)
        self._fade.setEndValue(1.)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade.setDuration(145)
        # Deleting the parent inside its child's finished signal is unsafe.
        self._fade.finished.connect(self.deleteLater)
        self._fade.start()

    def stop_watching(self):
        self.cancel_drag = None
        QApplication.instance().removeEventFilter(self)

    _desktop = None

    def set_desktop(self, placement):
        if placement != self._desktop:
            self._desktop = placement
            self.update()

    def set_action(self, label, colors):
        if (self._action, self._accent.name()) != (label, colors[0]):
            self._action = label
            self._accent, self._ink = map(QColor, colors)
            self.update()

    _avoid = None
    _avoid_side = None
    _fit_around = False
    _flip_x = _flip_y = False

    def clear_pointer(self, pos):
        # Transparent input does not exclude the previous frame from
        # QApplication.topLevelAt on Cocoa, even on the final release.
        if self.isVisible() and self.frameGeometry().contains(pos):
            self.follow(pos, self._avoid, fit_around=self._fit_around)

    def _fit_screen(self, cursor_pos, avoid=None):
        screen = QApplication.screenAt(cursor_pos) or self.screen()
        bounds = screen.availableGeometry()
        self._scale = min(1., bounds.width() * .46 / self._base_size.width(),
                          bounds.height() * .58 / self._base_size.height())
        if avoid is not None:
            # A centered navigator may leave no full-size slot on small screens.
            horizontal = max(avoid.left() - bounds.left(), bounds.right() - avoid.right()) - 5
            vertical = max(avoid.top() - bounds.top(), bounds.bottom() - avoid.bottom()) - 5
            fit = max(horizontal / self._base_size.width(), vertical / self._base_size.height())
            if 0 < fit < self._scale:
                self._scale = fit
        self.resize(self._base_size * self._scale)
        return bounds

    def follow_navigator(self, cursor_pos, host):
        """Keep the card on the same side while there is room for it."""
        bounds = self._fit_screen(cursor_pos)
        gap = 5
        x = cursor_pos.x()
        y = max(bounds.top(), min(cursor_pos.y() - 2, bounds.bottom() + 1 - self.height()))
        if not self.isVisible():
            self._flip_x = x < host.left()
        left = QPoint(x - self.width() - gap, y)
        right = QPoint(x + gap, y)
        first, other = (left, right) if self._flip_x else (right, left)
        rect = QRect(first, self.size())
        alternate = QRect(other, self.size())
        # After an edge forces a switch, leave room for hand movement before
        # switching back to clear the panel on a narrow display.
        can_return = (rect.intersects(host) and not alternate.intersects(host)
                      and bounds.contains(alternate.adjusted(-32, 0, 32, 0)))
        if not bounds.contains(rect) or can_return:
            self._flip_x = not self._flip_x
            first = other
        self.move(first)

    def follow(self, cursor_pos: QPoint, avoid=None, *, fit_around=False):
        bounds = self._fit_screen(cursor_pos, avoid if fit_around else None)
        pos = cursor_pos + self.CURSOR_OFFSET - QPoint(self.SHADOW, self.SHADOW)
        # Leave room before switching back so a one-pixel wobble cannot
        # repeatedly flip the entire card across the pointer.
        margin = 12
        right = bounds.right() + 1 - self.width()
        bottom = bounds.bottom() + 1 - self.height()
        self._flip_x = pos.x() > right - (margin if self._flip_x else 0)
        self._flip_y = pos.y() > bottom - (margin if self._flip_y else 0)
        if self._flip_x:
            pos.setX(cursor_pos.x() - self.width() - 5)
        if self._flip_y:
            pos.setY(cursor_pos.y() - self.height() - 5)
        pos.setX(max(bounds.left(), min(pos.x(), right)))
        pos.setY(max(bounds.top(), min(pos.y(), bottom)))
        self._avoid = avoid
        self._fit_around = fit_around
        previous = self._avoid_side
        self._avoid_side = None
        pad = margin if previous is not None else 0
        if avoid is not None and avoid.adjusted(-pad, -pad, pad, pad).intersects(QRect(pos, self.size())):
            options = [QPoint(avoid.left() - self.width() - 4, pos.y()),
                       QPoint(avoid.right() + 5, pos.y()), QPoint(pos.x(), avoid.bottom() + 5),
                       QPoint(pos.x(), avoid.top() - self.height() - 4)]
            overlaps = avoid.intersects(QRect(pos, self.size()))
            for side, point in sorted(enumerate(options), key=lambda item: (
                    item[0] != previous, (item[1] - pos).manhattanLength())):
                if not overlaps and side != previous:
                    break
                rect = QRect(point, self.size())
                if bounds.contains(rect) and not rect.contains(cursor_pos):
                    pos = point
                    self._avoid_side = side
                    break
        self.move(pos)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        m = self.SHADOW
        p.setOpacity(self._opacity)
        p.scale(self._scale, self._scale)
        card = QRectF(m, m, self._card_w, self._base_size.height() - 2 * m)
        # 柔和阴影：由外向内一圈圈加深、略向下偏
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(m, 0, -1):
            a = int(40 * (1 - i / m) ** 2) + 2
            p.setBrush(QColor(0, 0, 0, a))
            p.drawRoundedRect(card.adjusted(-i, -i + 3, i, i + 3),
                              self.RADIUS + i, self.RADIUS + i)
        # 整体圆角裁切：标题栏 + 内容区
        clip = QPainterPath()
        clip.addRoundedRect(card, self.RADIUS, self.RADIUS)
        p.save()
        p.setClipPath(clip)
        p.fillRect(card, self._body_bg)
        title = QRectF(card.left(), card.top(), card.width(), self.TITLE_H)
        p.fillRect(title, self._title_bg)
        body = QRectF(card.left(), card.top() + self.TITLE_H, card.width(), self._body_h)
        if self._thumb is not None:
            # 缩略图按宽度铺满，超高部分从顶部截取（看得到窗口上半部分）
            src_w = self._thumb.width()
            src_h = min(self._thumb.height(), src_w * body.height() / body.width())
            p.drawPixmap(body, self._thumb, QRectF(0, 0, src_w, src_h))
        else:
            # 占位：几行长短不一的淡色「文字线」，像一个终端窗口
            line = QColor(self._dim)
            line.setAlpha(70)
            p.setBrush(line)
            y = body.top() + 14
            for frac in (0.62, 0.45, 0.78, 0.34, 0.55, 0.7):
                if y + 4 > body.bottom() - 8:
                    break
                p.drawRoundedRect(QRectF(body.left() + 12, y, (body.width() - 24) * frac, 4), 2, 2)
                y += 14
        if self._desktop:
            screen, dest = self._desktop
            scale = min((body.width()-20)/screen.width(), (body.height()-16)/screen.height())
            width, height = screen.width()*scale, screen.height()*scale
            frame = QRectF(body.center().x()-width/2, body.center().y()-height/2, width, height)
            p.fillRect(body, self._body_bg)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(self._dim, 1))
            p.drawRoundedRect(frame, 4, 4)
            window = QRectF(frame.x()+(dest.x()-screen.x())*scale, frame.y()+(dest.y()-screen.y())*scale,
                            dest.width()*scale, dest.height()*scale)
            fill = QColor(self._accent)
            fill.setAlpha(90)
            p.setBrush(fill)
            p.setPen(QPen(self._accent, 2))
            p.drawRoundedRect(window.intersected(frame), 3, 3)
        if self._action:
            p.setFont(self._font)
            fm = p.fontMetrics()
            details = self._details
            if self._desktop:
                details = f'≈ {dest.width()} × {dest.height()} px'
            detail = fm.elidedText(details, Qt.TextElideMode.ElideMiddle, self._card_w - 18)
            p.setPen(self._fg)
            p.drawText(QRectF(m, body.bottom(), self._card_w, 21), int(Qt.AlignmentFlag.AlignCenter), detail)
            banner = QRectF(m, body.bottom() + 21, self._card_w, 25)
            p.fillRect(banner, self._accent)
            p.setPen(self._ink)
            p.drawText(banner.adjusted(9, 0, -9, 0), int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), 'Esc')
            p.drawText(banner.adjusted(9, 0, -40, 0), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                       fm.elidedText(self._action, Qt.TextElideMode.ElideRight, self._card_w - 52))
        # 标题栏与内容区之间的分隔线
        sep = QColor(0, 0, 0, 60)
        p.fillRect(QRectF(card.left(), body.top() - 1, card.width(), 1), sep)
        p.restore()
        # 红黄绿三个圆点
        cy = card.top() + self.TITLE_H / 2
        for i, c in enumerate(('#ff5f57', '#febc2e', '#28c840')):
            p.setBrush(QColor(c))
            p.drawEllipse(QPointF(card.left() + 12 + i * 14, cy), 4.5, 4.5)
        # 窗口色圆点 + 标题
        x = card.left() + 12 + 3 * 14 + 4
        p.setBrush(self._dot)
        p.drawEllipse(QPointF(x + 4, cy), 3.5, 3.5)
        p.setPen(self._fg)
        p.setFont(self._font)
        p.drawText(QRectF(x + 12, card.top(), card.right() - (x + 12) - 8, self.TITLE_H),
                   int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), self._title)
        # 描边
        border = QColor(self._accent)
        border.setAlpha(150)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(border, 1))
        p.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), self.RADIUS, self.RADIUS)
        p.end()


class _ToolbarCheckBox(QCheckBox):
    """工具栏复选框：去掉 QCheckBox 固有的右侧空白，使其外框紧贴“指示器+文字”，
    与 QPushButton 一样填满自身外框。这样组与组之间的分隔线左右间距才会对称
    （否则复选框尾随的空白会让其后的分隔线显得偏左）。

    在紧贴的基础上再追加一点固定尾随间距（trail_gap），让相邻的多个复选框之间
    不至于挤在一起；默认 8px。"""

    def __init__(self, *args, trail_gap=8, **kwargs):
        super().__init__(*args, **kwargs)
        self._trail_gap = trail_gap
        self._before_separator = False

    def set_before_separator(self, value):
        if self._before_separator != value:
            self._before_separator = value
            self.updateGeometry()

    def sizeHint(self):
        s = super().sizeHint()
        if self._before_separator:
            return s  # Match the native Pin checkbox beside a divider.
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        # 样式给出的文字区域起点（指示器 + 间距之后）
        contents = self.style().subElementRect(
            QStyle.SubElement.SE_CheckBoxContents, opt, self)
        text_w = self.fontMetrics().horizontalAdvance(self.text())
        # 文字实际宽度（horizontalAdvance 含右侧 bearing，故 -2 不会裁剪字形），
        # 再加上固定尾随间距，避免相邻复选框互相紧贴
        logical = QStyle.visualRect(opt.direction, opt.rect, contents)
        want = logical.x() + text_w - 2
        if want > 0:
            s.setWidth(want + self._trail_gap)
        return s


class _FlowSeparator(QWidget):
    """流式布局中的垂直分隔符，外观与 QToolBar::separator 一致：
    宽度 12px（线居中），配合 FlowLayout 的 h_spacing=5 形成左右各约 11px 的对称间距。
    画一条 1px 实线，颜色随主题更新（见 set_line_color）。"""

    def __init__(self, parent=None, color="#3d3d5c"):
        super().__init__(parent)
        self.setObjectName("_flow_separator")
        self.setFixedWidth(2)  # 线居中，两侧由 FlowLayout 的 h_spacing 提供对称间距
        self.setFixedHeight(22)
        self._color = QColor(color)

    def set_line_color(self, color):
        self._color = QColor(color)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        pen = QPen(self._color)
        pen.setWidth(1)
        p.setPen(pen)
        x = self.width() // 2
        p.drawLine(x, 4, x, self.height() - 4)
        p.end()


class _NavResizeHandle(QWidget):
    """内嵌导航面板与下方 Explorer/Git/Remote 之间的可拖拽分隔条：
    上下拖动改变导航列表高度（即调整二者相对高度）。

    外观仿 Git graph 上方的 QSplitter 分隔条：中间画一条带圆角的「抓手」
    （默认 #3d3d5c，hover/拖拽时高亮 #667eea），比单纯一条细线更易识别可拖拽。"""

    _IDLE = "#3d3d5c"
    _ACTIVE = "#667eea"

    def set_colors(self, idle: str, active: str):
        """按主题下发抓手颜色（idle=边框色，active=强调色）。"""
        if idle:
            self._IDLE = idle
        if active:
            self._ACTIVE = active
        self.update()

    def __init__(self, on_drag, on_release, parent=None):
        super().__init__(parent)
        self._on_drag = on_drag          # callback(delta_y:int)：实时调整高度
        self._on_release = on_release    # callback()：拖拽结束后落盘
        self.setFixedHeight(10)
        # 用 QSplitter 同款「上下分隔条」光标，悬停时一眼能看出可拖拽
        self.setCursor(Qt.CursorShape.SplitVCursor)
        self._press_y = None
        self._hover = False

    def _color(self):
        return self._ACTIVE if (self._hover or self._press_y is not None) else self._IDLE

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        # 居中画一条圆角抓手，左右各留 8px 边距（与 Git 分隔条 margin 一致）
        grip_h = 4
        x = 8
        y = (h - grip_h) / 2
        rect = QRectF(x, y, max(0, w - 2 * x), grip_h)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self._color()))
        painter.drawRoundedRect(rect, grip_h / 2, grip_h / 2)

    def enterEvent(self, event):
        self._hover = True
        self.update()

    def leaveEvent(self, event):
        self._hover = False
        if self._press_y is None:
            self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_y = event.globalPosition().y()
            self.update()

    def mouseMoveEvent(self, event):
        if self._press_y is not None:
            y = event.globalPosition().y()
            delta = int(y - self._press_y)
            if delta:
                self._press_y = y
                self._on_drag(delta)

    def mouseReleaseEvent(self, event):
        if self._press_y is not None:
            self._press_y = None
            self.update()
            self._on_release()
