"""窗口快速导航面板（从 main_window.py 拆出）。

永远置顶的小窗口：列出所有打开的 Stellar 主窗口，支持切换 / 重命名 / 关闭，
并显示输出、等待操作、完成和错误提醒。与 MainWindow 是双向关系——MainWindow 实例化
本面板，本面板反向调用 MainWindow 的静态方法与类型判断。为打破 import 环，
这里对 MainWindow 用延迟模块引用（只在方法内访问 main_window.MainWindow）。
"""
import ctypes
import hashlib
from dataclasses import dataclass
import math
import os
from html import escape
from pathlib import Path
import re
import sys
import time
import weakref

from PyQt6 import sip
from PyQt6.QtCore import Qt, QAbstractNativeEventFilter, QEvent, QModelIndex, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QSize, QTimer, QVariantAnimation, pyqtSignal
from PyQt6.QtGui import QAction, QActionGroup, QBrush, QColor, QCursor, QFont, QIcon, QKeySequence, QShortcut, QMouseEvent, QPainter, QPen, QPolygonF, QRegion
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMenu, QPushButton, QStyle,
    QStyleOptionViewItem, QStyledItemDelegate, QToolButton, QToolTip, QVBoxLayout, QWidget, QWIDGETSIZE_MAX,
)
from message_box import MessageBox as QMessageBox

import app_config
from git_widget import _make_git_tool_icon
from widgets import SIDEBAR_ACTION_RIGHT_MARGIN, SIDEBAR_ACTION_SPACING
from i18n import t
from main_window_theme import menu_qss
from themes import readable_on_light, waiting_input_color
from window_group_move import (GroupMoveGrip, cancel_pending_placement, move_window_to_point,
                               move_windows_to_screen)
from app_logging import get_logger

logger = get_logger(__name__)


# Zero means idle. A higher priority wins when several panes need attention.
NAV_PRIORITY = {"done": 1, "waiting": 2, "alert": 3}
NAV_COLORS = {1: "#2ecc71", 3: "#ef4444"}
NAV_ATTENTION_ROLE = Qt.ItemDataRole.UserRole + 1
NAV_OUTPUT_ROLE = Qt.ItemDataRole.UserRole + 2
_NAV_PULSE_ROLE = Qt.ItemDataRole.UserRole + 3
_NAV_NUMBER_ROLE = Qt.ItemDataRole.UserRole + 4
_NAV_TIP_ROLE = Qt.ItemDataRole.UserRole + 5
_PULSE_EPOCH = time.monotonic()
_MARKER_RADIUS = 4
_LIST_MARKER_INSET = 14
# Leave twelve logical pixels between the clipped title and the dot's left edge.
_LIST_MARKER_TEXT_RESERVE = _LIST_MARKER_INSET + _MARKER_RADIUS + 12


@dataclass
class _SearchActivation:
    target: weakref.ReferenceType
    deadline: float
    request: object = None


def _maximize_for_batch(window):
    if QApplication.platformName() == "cocoa" and not window.isMinimized():
        try:
            from AppKit import NSWindow, NSWindowAbove, NSWindowBelow, NSWindowNumberListAllApplications

            native = window._native_ns_window()
            if (native is not None and native.isVisible() and native.isOnActiveSpace()
                    and not native.isKeyWindow() and not native.isMainWindow()
                    and not native.isMiniaturized() and not native.attachedSheet()
                    and not native.parentWindow() and not native.childWindows()
                    and len(native.tabbedWindows() or ()) <= 1):
                # AppKit synchronously animates zoom on an ordered-in window.
                # Zoom while ordered out so Qt and AppKit still save the real
                # restore frame. Restore stacking before returning to the event loop.
                order = list(NSWindow.windowNumbersWithOptions_(NSWindowNumberListAllApplications) or ())
                number = native.windowNumber()
                if number in order:
                    index = order.index(number)
                    above = order[index - 1] if index else 0
                    native.orderOut_(None)
                    try:
                        window.showMaximized()
                    finally:
                        try:
                            native.orderWindow_relativeTo_(NSWindowBelow if above else NSWindowAbove, above)
                        finally:
                            if not native.isVisible():
                                native.orderBack_(None)
                    # Stage Manager can resize the window when it is ordered
                    # back in, clearing the zoom that succeeded while hidden.
                    if not window.isMaximized():
                        window.showMaximized()
                    return
        except Exception:
            logger.debug("Native batch maximize unavailable", exc_info=True)
    if window.isMinimized():
        window.showNormal()
    window.showMaximized()


def _fit_restored_zoom(window):
    # A minimized zoomed window can retain the pre-animation Dock inset.
    # AppKit still considers it zoomed, so another zoom: would unzoom it.
    if not window.isMaximized() or window.isMinimized():
        return
    native = window._native_ns_window()
    if (native is None or not native.isVisible() or native.isMiniaturized()
            or not native.isZoomed() or native.inLiveResize()):
        return
    screen = native.screen()
    if screen is not None:
        frame = screen.visibleFrame()
        if native.frame() != frame:
            native.setFrame_display_(frame, True)


def _restore_from_dock(window, request_is_current, finished):
    # Qt sets its minimized bit before AppKit finishes moving the window to
    # the Dock. An earlier restore can be undone by that pending transition.
    wait_for_dock = time.monotonic() + 0.65
    deadline = wait_for_dock + 2

    def check():
        if not request_is_current():
            return
        if (sip.isdeleted(window) or not window.isVisible()
                or getattr(window, '_closing_in_progress', False)
                or getattr(window, '_force_closing', False)):
            finished(False)
            return
        native = window._native_ns_window()
        in_dock = native is not None and native.isMiniaturized()
        if window.isMinimized():
            if in_dock or native is None or time.monotonic() >= wait_for_dock:
                window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
        elif in_dock:
            # AppKit can finish minimizing after Qt has cleared the bit.
            native.deminiaturize_(None)
        elif native is None or native.isVisible():
            finished(True)
            return
        if time.monotonic() < deadline:
            QTimer.singleShot(40, check)
        else:
            finished(False)

    QTimer.singleShot(0, check)


def _output_pulse_alpha(seed, elapsed):
    # Separate the starting phase and period so simultaneous output can drift apart.
    phase = (seed & 0xffff) / 65536
    period = 1.75 + 0.65 * ((seed >> 16) / 65535)
    return 0.72 + 0.28 * math.cos(math.tau * (phase + elapsed / period))


# 未收到主题前的兜底配色（与 themes.THEMES['深蓝'] 一致）。
# 面板样式一律从 self._theme 取色，MainWindow._apply_theme 会调 apply_theme()
# 把当前主题字典（themes.py 的一项）灌进来，浅色主题下不再是一块深色补丁。
_FALLBACK_THEME = {
    'bg_dark': '#1a1a2e',
    'bg_medium': '#16213e',
    'bg_light': '#2d2d44',
    'bg_lighter': '#3d3d5c',
    'bg_hover': '#4d4d6c',
    'border': '#3d3d5c',
    'accent': '#667eea',
    'text': '#eaeaea',
    'text_dim': '#888888',
}


def _window_screen_key(w):
    """窗口所在屏幕的标识（同 MainWindow._screen_key 分桶）；
    构造中/已销毁等取不到时归 None。"""
    try:
        return w._screen_key()
    except Exception:
        return None


def _window_list_info(windows, compact):
    # Compact rows normally ignore title changes. Shared folders update their
    # tab suffix directly from windowTitleChanged without rebuilding the list.
    rows = []
    for window in windows:
        cwd = getattr(window, "_window_cwd", None)
        title = None if compact and cwd else window.windowTitle()
        rows.append((id(window), title, window.get_window_color(), _window_screen_key(window), cwd))
    return rows


def _shows_output_marker(item, viewed_window_id):
    return (item.data(NAV_OUTPUT_ROLE) and not item.data(NAV_ATTENTION_ROLE)
            and item.data(Qt.ItemDataRole.UserRole) != viewed_window_id)


class NavListWidget(QListWidget):
    """窗口列表：拖拽由本控件自己跑，不走系统原生拖放（QDrag）。

    - 列表内松手 = 排序（model().moveRow，照常发 rowsMoved）；
    - 拖出本窗口松手 → 发 dropped_outside(窗口 id, 松手全局坐标)，由面板搬窗口；
    - 拖动途中按 Esc = 取消，什么都不动。
    不用 QDrag 的原因：macOS 原生拖放落在「不接收」的地方时，拖影会先飞回原处
    才结束，窗口要等动画放完才动；而且 Esc 取消与真松手系统都只报「未接收」，
    分不出来。自己跑拖拽，松手即刻生效，Esc 也由 grabKeyboard 直接收到。
    """

    # 窗口 id 是 64 位的 id(window)；声明成 int 会被 Qt 截成 32 位 C++ int，
    # 面板拿去查 _window_refs 永远查不到（v1.35.5～1.35.7 拖出没反应的根因）
    dropped_outside = pyqtSignal(object, QPoint)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.drag_hint_label = QLabel(t("window.drag_hint"), self)
        self.drag_hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.drag_hint_label.hide()
        self.preferred_height = None
        self._drag_row = None     # 正在拖的行；None = 没在拖
        self._drop_row = None     # 列表内的插入位置（插在该行之前；== count 表示末尾）
        self._ghost = None        # 跟随光标的拖影卡片（widgets.TabDragPreview）
        self.indicator_color = QColor('#667eea')
        self.ghost_theme = None   # 面板 _apply_style 灌入当前主题，拖影卡片按它配色
        self.thumbnail_provider = None  # wid → QPixmap：拖影里显示的窗口缩略图（面板提供）

        self.merge_target = None
        self._hint_window = None
        self._drag_watch = QTimer(self)
        self._drag_watch.setInterval(60)
        self._drag_watch.timeout.connect(self._check_drag_button)
        self._cancelled_drag = False
        self.viewed_window_id = None
        self.waiting_color = waiting_input_color({})
        self.output_color = QColor('#a6b9d2')
        self._pulse_window = None
        self._pulse_region = QRegion()
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(80)
        self._pulse_timer.timeout.connect(self._paint_next_pulse)

    def show_drag_hint(self, visible):
        self.drag_hint_label.setVisible(visible)
        self._fit_drag_hint()

    def _fit_drag_hint(self):
        hint = self.drag_hint_label
        height = 0 if hint.isHidden() else hint.sizeHint().height()
        if self.viewportMargins().bottom() != height:
            self.setViewportMargins(0, 0, 0, height)
        if height:
            view = self.viewport().geometry()
            hint.setGeometry(view.left(), view.bottom() + 1, view.width(), height)
            full = t("window.drag_hint")
            metrics = hint.fontMetrics()
            text = full if metrics.horizontalAdvance(full) <= view.width() else t("window.short_drag_hint")
            hint.setText(metrics.elidedText(text, Qt.TextElideMode.ElideRight, view.width()))
            hint.setToolTip(full)
            hint.setAccessibleName(full)

    def sizeHint(self):
        size = super().sizeHint()
        if self.preferred_height is not None:
            size.setHeight(self.preferred_height)
        return size

    def sync_pulse(self):
        region = QRegion()
        if self.isVisible() and not self.window().isMinimized():
            viewport = self.viewport().rect()
            for row in range(self.count()):
                item = self.item(row)
                if item.isHidden() or not _shows_output_marker(item, self.viewed_window_id):
                    continue
                rect = self.visualItemRect(item)
                if rect.intersects(viewport):
                    x = min(rect.right(), viewport.right()) - _LIST_MARKER_INSET
                    marker = QRect(x - 5, rect.center().y() - 5, 11, 11)
                    region |= QRegion(marker.intersected(viewport))
        self._pulse_region = region
        if region.isEmpty():
            self._pulse_timer.stop()
        elif not self._pulse_timer.isActive():
            self._pulse_timer.start()

    def _paint_next_pulse(self):
        self.viewport().update(self._pulse_region)

    def showEvent(self, event):
        super().showEvent(event)
        handle = self.window().windowHandle()
        if handle is not self._pulse_window:
            if self._pulse_window is not None and not sip.isdeleted(self._pulse_window):
                self._pulse_window.windowStateChanged.disconnect(self.sync_pulse)
            self._pulse_window = handle
            if handle is not None:
                # Cocoa may deliver the child show event before clearing the minimized state.
                handle.windowStateChanged.connect(self.sync_pulse, Qt.ConnectionType.QueuedConnection)
        self.sync_pulse()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_drag_hint()
        self.sync_pulse()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self.sync_pulse()

    def hideEvent(self, event):
        if self.is_dragging():
            self._cancel_drag()
        self._pulse_timer.stop()
        self._pulse_region = QRegion()
        super().hideEvent(event)

    def is_dragging(self) -> bool:
        return self._drag_row is not None

    # ---- 拖拽生命周期 ----
    def startDrag(self, supported_actions):
        """QAbstractItemView 判定开始拖拽时调用：改为启动自绘拖拽，立即返回。"""
        row = self.currentRow()
        item = self.item(row) if row >= 0 else None
        if item is None:
            return
        self._cancelled_drag = False
        self._drag_row = row
        self._drag_id = item.data(Qt.ItemDataRole.UserRole)
        self._missed_release = False
        self._native_button = None
        if sys.platform == 'darwin':
            try:
                from AppKit import NSEvent
                self._native_button = lambda: bool(NSEvent.pressedMouseButtons() & 1)
            except ImportError:
                pass
        elif sys.platform == 'win32':
            self._native_button = lambda: bool(ctypes.windll.user32.GetAsyncKeyState(1) & 0x8000)
        if self._native_button and not self._native_button():
            self._native_button = None  # Synthetic or remapped mouse buttons.
        QApplication.instance().installEventFilter(self)
        self._drag_watch.start()
        self._drop_row = None
        # 焦点通常在终端上：拖动期间接管键盘，Esc 才送得到这里
        self.grabKeyboard()

    def eventFilter(self, obj, event):
        if getattr(self, '_drag_row', None) is not None:
            kind = event.type()
            if (kind == QEvent.Type.ApplicationDeactivate
                    or (kind == QEvent.Type.ApplicationStateChange and
                        QApplication.applicationState() != Qt.ApplicationState.ApplicationActive)
                    or (kind == QEvent.Type.UngrabMouse and obj in (self, self.viewport()))
                    or (kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton
                        and isinstance(obj, QWidget) and obj not in (self, self.viewport()))):
                self._cancel_drag()
        return super().eventFilter(obj, event)

    def _check_drag_button(self):
        # A screenshot overlay can swallow mouse-up without deactivating Qt.
        # The floating macOS panel consumes AppKit events and forwards them
        # with sendEvent. Qt's global button mask stays empty during that drag.
        held = (self._native_button() if self._native_button else
                bool(QApplication.mouseButtons() & Qt.MouseButton.LeftButton))
        if not held and self._missed_release:
            self._cancel_drag()
        self._missed_release = not held

    def _cancel_drag(self):
        if self.is_dragging():
            self._cancelled_drag = True
            self._end_drag()

    def mousePressEvent(self, event):
        if self.is_dragging():
            self._cancel_drag()
        self._cancelled_drag = False
        super().mousePressEvent(event)

    def _create_ghost(self, item):
        from widgets import TabDragPreview
        # 标题去掉列表里的「N. 」序号；圆点用条目文字色（即窗口色）
        title = re.sub(r'^\d+\.\s*', '', item.text())
        thumb = None
        wid = item.data(Qt.ItemDataRole.UserRole)
        if self.thumbnail_provider is not None and wid is not None:
            try:
                thumb = self.thumbnail_provider(wid)
            except Exception:
                logger.debug("NavListWidget: thumbnail failed", exc_info=True)
        return TabDragPreview(title, self.ghost_theme, item.foreground().color().name(),
                              thumbnail=thumb)

    def _clear_hint(self):
        if self._hint_window is not None and not sip.isdeleted(self._hint_window):
            self._hint_window._hide_tab_drop_hint()
        self._hint_window = None

    def _move_ghost(self, gpos):
        import drag_feedback
        host = self.window().frameGeometry()
        # Move once before hit testing. Cocoa can report the previous card
        # as the top window even though it is transparent to mouse input.
        if self._ghost is not None and self._ghost.isVisible():
            self._ghost.follow_navigator(gpos, host)
        pair = self.merge_target(self._drag_id, gpos) if self.merge_target else None
        if self._hint_window is not None and (not pair or self._hint_window is not pair[1]):
            self._clear_hint()
        # An embedded navigator can merge into its own host, but must not move windows over it.
        if not pair and host.contains(gpos):
            if self._ghost is not None:
                self._ghost.hide()
            return
        if self._ghost is None:
            item = self.item(self._drag_row)
            if item is None:
                return
            self._ghost = self._create_ghost(item)
            self._ghost.watch_drag(self._cancel_drag, item.text())
        label, action = t('tab.drag_move'), 'detach'
        if pair:
            src, dst = pair
            error = dst._window_merge_error(src)
            if error:
                self._clear_hint()
                label, action = t(error), 'stay'
            else:
                label, action = t('tab.merge_all', count=src.tab_widget.count()), 'merge'
                self._hint_window = dst
                dst._show_tab_drop_hint(global_pos=gpos)
                dst._update_tab_drop_caret(gpos, label)
        self._ghost.set_action(label, drag_feedback.color(action, self.ghost_theme or {}))
        if not self._ghost.isVisible():
            self._ghost.follow_navigator(gpos, host)
            self._ghost.show()

    def _end_drag(self):
        self._drag_row = None
        self._drop_row = None
        self._drag_watch.stop()
        QApplication.instance().removeEventFilter(self)
        self._clear_hint()
        self.releaseKeyboard()
        self.setState(self.State.NoState)
        if self._ghost is not None:
            QApplication.instance().removeEventFilter(self._ghost)
            self._ghost.cancel_drag = None
            self._ghost.hide()
            self._ghost.deleteLater()
            self._ghost = None
        self.viewport().update()

    def _drop_row_at(self, vpos):
        """视口坐标 → 插入位置；不在视口里返回 None。"""
        if not self.viewport().rect().contains(vpos):
            return None
        idx = self.indexAt(vpos)
        if not idx.isValid():
            return self.count()
        rect = self.visualRect(idx)
        return idx.row() + (1 if vpos.y() > rect.center().y() else 0)

    def mouseMoveEvent(self, event):
        if self._cancelled_drag and event.buttons() & Qt.MouseButton.LeftButton:
            return
        if self.is_dragging() and not event.buttons() & Qt.MouseButton.LeftButton:
            if not self._native_button or not self._native_button():
                self._cancel_drag()
            return
        if not self.is_dragging():
            super().mouseMoveEvent(event)
            if not self.is_dragging():  # startDrag can run on this very move.
                return
        gpos = event.globalPosition().toPoint()
        self._move_ghost(gpos)
        vpos = self.viewport().mapFromGlobal(gpos)
        # 贴近上下边缘时自动滚动，长列表也能排到看不见的位置
        sb = self.verticalScrollBar()
        if self.viewport().rect().contains(QPoint(1, vpos.y())):
            if vpos.y() < 16:
                sb.setValue(sb.value() - sb.singleStep())
            elif vpos.y() > self.viewport().height() - 16:
                sb.setValue(sb.value() + sb.singleStep())
        new_row = self._drop_row_at(vpos)
        if new_row != self._drop_row:
            self._drop_row = new_row
            self.viewport().update()
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._cancelled_drag:
            event.accept()
            return
        if not self.is_dragging():
            return super().mouseReleaseEvent(event)
        if event.button() != Qt.MouseButton.LeftButton:
            return
        # 不交给基类：否则松手会被当成一次单击而切换窗口
        src = self._drag_row
        item = self.item(src)
        wid = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        gpos = event.globalPosition().toPoint()
        dst = self._drop_row_at(self.viewport().mapFromGlobal(gpos))
        self._end_drag()
        if wid != self._drag_id:
            return
        if dst is not None:
            if dst not in (src, src + 1):
                self.model().moveRow(QModelIndex(), src, QModelIndex(), dst)
        elif wid is not None:
            self.dropped_outside.emit(wid, gpos)
        event.accept()

    def keyPressEvent(self, event):
        if self.is_dragging() and event.key() == Qt.Key.Key_Escape:
            self._cancel_drag()  # 之后手还按着移动/松手都按普通事件处理，不会搬窗口
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.is_dragging() or self._drop_row is None:
            return
        # 列表内插入位置指示线
        if self._drop_row < self.count():
            y = self.visualRect(self.model().index(self._drop_row, 0)).top()
        else:
            last = self.visualRect(self.model().index(self.count() - 1, 0))
            y = last.bottom() + 1
        p = QPainter(self.viewport())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self.indicator_color)
        p.drawRect(4, max(0, y - 1), self.viewport().width() - 8, 3)
        p.end()


class _NavigatorNameTip(QLabel):
    def __init__(self, parent):
        super().__init__(parent, flags=Qt.WindowType.ToolTip
                         | Qt.WindowType.WindowTransparentForInput
                         | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.keycap = QLabel(self)
        self.keycap.setTextFormat(Qt.TextFormat.PlainText)
        self.keycap.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._theme = _FALLBACK_THEME

    def apply_theme(self, theme):
        self._theme = theme
        self.setStyleSheet(f"background: transparent; color: {theme['text']};")
        self.keycap.setStyleSheet(
            f"background: {theme['bg_hover']}; color: {theme['text']};"
            f"border: 1px solid {theme['border']}; border-radius: 5px;"
            "padding: 1px 6px; font-weight: 600;"
        )

    def fit_content(self, keys, path, max_width):
        self.keycap.setText(keys)
        self.keycap.adjustSize()
        self.keycap.setVisible(bool(keys))
        left = 9 if keys else 12
        if keys:
            left += self.keycap.width() + (10 if path else 0)
        right = 12 if path else 9
        self.setContentsMargins(left, 0, right, 0)
        metrics = self.fontMetrics()
        self.setText(metrics.elidedText(path, Qt.TextElideMode.ElideMiddle,
                                        max(0, max_width - left - right - 2)))
        height = max(metrics.height() + 10, self.keycap.height() + 10 if keys else 0)
        self.resize(min(max_width, left + metrics.horizontalAdvance(self.text()) + right + 2), height)
        if keys:
            self.keycap.move(9, (height - self.keycap.height()) // 2)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor(self._theme['bg_light']))
        painter.setPen(QColor(self._theme['border']))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)
        painter.end()
        super().paintEvent(event)


class NoHighlightDelegate(QStyledItemDelegate):
    """自定义 delegate，禁用默认的选中高亮，使用 item 的背景色"""

    def __init__(self, parent):
        super().__init__(parent)
        self._tooltip_key = None
        self._name_tip = None

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        # Allow the title's last character to scroll past the pinned dot.
        if index.data(NAV_ATTENTION_ROLE) or _shows_output_marker(index, getattr(option.widget, 'viewed_window_id', None)):
            size.setWidth(size.width() + _LIST_MARKER_TEXT_RESERVE)
        return size

    def clear_clipped_tooltip(self):
        if self._name_tip is not None:
            self._name_tip.hide()
        self._tooltip_key = None

    def _show_name_tip(self, view, item, list_rect, row):
        if self._name_tip is None:
            self._name_tip = _NavigatorNameTip(view)
        tip = self._name_tip
        tip.apply_theme(view.ghost_theme or _FALLBACK_THEME)
        screen = QApplication.screenAt(row.center()) or view.screen()
        bounds = screen.availableGeometry()
        side = max(list_rect.left() - bounds.left(), bounds.right() - list_rect.right()) - 9
        width = min(640, bounds.width(), side if side >= 240 else bounds.width())
        keys, path = item.data(_NAV_TIP_ROLE) or ("", item.toolTip())
        tip.fit_content(keys, path, width)
        position = self._tooltip_position(list_rect, row, tip.size(), bounds)
        if position is None:
            tip.hide()
            return
        tip.move(position)
        tip.show()

    @staticmethod
    def _tooltip_position(list_rect, row_rect, size, screen):
        if size.isEmpty() or size.width() > screen.width() or size.height() > screen.height():
            return None
        gap = 9
        max_x = screen.right() + 1 - size.width()
        max_y = screen.bottom() + 1 - size.height()
        y = max(screen.top(), min(row_rect.center().y() - size.height() // 2, max_y))
        right = list_rect.right() + 1 + gap
        left = list_rect.left() - gap - size.width()
        if right <= max_x:
            return QPoint(right, y)
        if left >= screen.left():
            return QPoint(left, y)
        x = max(screen.left(), min(list_rect.left(), max_x))
        above = list_rect.top() - gap - size.height()
        below = list_rect.bottom() + 1 + gap
        if above >= screen.top():
            return QPoint(x, above)
        if below <= max_y:
            return QPoint(x, below)
        # A fullscreen list may leave only the hovered row available.
        if row_rect.top() <= y and y + size.height() <= row_rect.bottom() + 1:
            return QPoint(x, y)
        return None

    def show_clipped_tooltip(self, view, item, *, show_full=False):
        if item and item.toolTip():
            index = view.indexFromItem(item)
            opt = QStyleOptionViewItem()
            view.initViewItemOption(opt)
            self.initStyleOption(opt, index)
            opt.rect = view.visualRect(index)
            style = view.style()
            rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, view)
            margin = style.pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, opt, view) + 1
            rect.adjust(margin, 0, -margin, 0)
            visible = view.viewport().visibleRegion().boundingRect()
            if index.data(NAV_ATTENTION_ROLE) or _shows_output_marker(index, view.viewed_window_id):
                right = min(view.viewport().rect().right(), opt.rect.right())
                visible.setRight(min(visible.right(), right - _LIST_MARKER_TEXT_RESERVE - 1))
            if (show_full or rect.left() < visible.left() or
                    rect.left() + opt.fontMetrics.horizontalAdvance(opt.text) - 1 >
                    min(rect.right(), visible.right())):
                row_rect = opt.rect.intersected(view.viewport().visibleRegion().boundingRect())
                if not row_rect.isEmpty():
                    viewport = view.viewport()
                    origin = viewport.mapToGlobal(QPoint())
                    list_rect = viewport.visibleRegion().boundingRect().translated(origin)
                    key = (item.data(Qt.ItemDataRole.UserRole), item.toolTip(), list_rect, opt.rect)
                    if self._tooltip_key != key:
                        self._tooltip_key = key
                        row = row_rect.translated(origin)
                        self._show_name_tip(view, item, list_rect, row)
                    return
        self.clear_clipped_tooltip()

    def paint(self, painter, option, index):
        # 先绘制 item 的背景色
        bg_brush = index.data(Qt.ItemDataRole.BackgroundRole)
        if bg_brush:
            painter.fillRect(option.rect, bg_brush)

        # 移除选中状态标志，防止绘制默认高亮
        opt = QStyleOptionViewItem(option)
        opt.state = opt.state & ~QStyle.StateFlag.State_Selected
        opt.state = opt.state & ~QStyle.StateFlag.State_HasFocus

        attention = index.data(NAV_ATTENTION_ROLE)
        if not attention and not _shows_output_marker(index, getattr(option.widget, 'viewed_window_id', None)):
            super().paint(painter, opt, index)
            return

        # Pin the marker inside the viewport even when the title scrolls horizontally.
        r = option.rect
        view = option.widget
        right = min(r.right(), view.viewport().rect().right()) if view is not None else r.right()
        center = QPoint(right - _LIST_MARKER_INSET, r.center().y())
        text_rect = QRect(r)
        text_rect.setRight(right - _LIST_MARKER_TEXT_RESERVE - 1)
        painter.save()
        painter.setClipRect(text_rect, Qt.ClipOperation.IntersectClip)
        super().paint(painter, opt, index)
        painter.restore()

        _paint_window_marker(painter, center, index, view)


def _paint_window_marker(painter, center, item, listing):
    _paint_status_dot(painter, center, listing, item.data(NAV_ATTENTION_ROLE),
                      item.data(_NAV_PULSE_ROLE))


def _status_color(listing, attention, seed, *, ahead=0.0):
    if attention == NAV_PRIORITY['waiting']:
        color = QColor(listing.waiting_color)
    elif attention:
        color = QColor(NAV_COLORS[attention])
    elif seed is not None:
        color = QColor(listing.output_color)
        color.setAlphaF(_output_pulse_alpha(seed, time.monotonic() - _PULSE_EPOCH + ahead))
    else:
        return QColor(Qt.GlobalColor.transparent)
    return color


def _paint_status_dot(painter, center, listing, attention, seed):
    _draw_dot(painter, center, _status_color(listing, attention, seed), _MARKER_RADIUS)


def _draw_dot(painter, center, color, radius):
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawEllipse(center, radius, radius)
    painter.restore()


class _WindowSwitchButton(QToolButton):
    """Summarize the other windows in this embedded switcher while it is visible."""

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self._marker = None
        self._hover_blocked = False
        self.setMouseTracking(True)
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(80)
        self._pulse_timer.timeout.connect(self._update_dot)

    def enterEvent(self, event):
        super().enterEvent(event)
        self._open_on_hover()

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        # A native menu grab can end without delivering another enter event.
        self._open_on_hover()

    def leaveEvent(self, event):
        if not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self._clear_hover_block()
        super().leaveEvent(event)

    def block_hover_under_cursor(self):
        if (self.panel._switch_on_hover and not self._hover_blocked
                and self.rect().contains(self.mapFromGlobal(QCursor.pos()))):
            # A menu grabs the mouse. Qt can omit the button's leave event on
            # dismissal, or send it a synthetic enter while the pointer is still.
            self._hover_blocked = True
            QApplication.instance().installEventFilter(self)

    def _clear_hover_block(self):
        if self._hover_blocked:
            self._hover_blocked = False
            QApplication.instance().removeEventFilter(self)

    def _open_on_hover(self):
        if (self.panel._switch_on_hover and not self._hover_blocked and self.isVisible()
                and QApplication.activeWindow() in (None, self.window())
                and self.rect().contains(self.mapFromGlobal(QCursor.pos()))
                and not QApplication.mouseButtons() and QApplication.activePopupWidget() is None
                and QApplication.activeModalWidget() is None
                and QApplication.applicationState() == Qt.ApplicationState.ApplicationActive):
            self.panel._show_folded_windows(from_hover=True)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip and self.panel._folded_menu is not None:
            event.accept()
            return True
        return super().event(event)

    def _dot_rect(self):
        radius = _MARKER_RADIUS
        return QRectF(self.width() - 13 - radius, self.height() / 2 - radius,
                      2 * radius, 2 * radius)

    def _update_dot(self):
        self.update(self._dot_rect().toAlignedRect())

    def sync_marker(self):
        marker = None
        if self.isVisible() and not self.window().isMinimized():
            listing = self.panel.window_list
            for row in range(listing.count()):
                item = listing.item(row)
                if item.data(Qt.ItemDataRole.UserRole) == listing.viewed_window_id:
                    continue
                priority = item.data(NAV_ATTENTION_ROLE) or 0
                if priority and (marker is None or priority > marker[0]):
                    marker = (priority, None)
                if marker is None and item.data(NAV_OUTPUT_ROLE):
                    marker = (False, item.data(_NAV_PULSE_ROLE))
        if marker != self._marker:
            self._marker = marker
            self._update_dot()
        if marker is None or marker[0]:
            self._pulse_timer.stop()
        elif not self._pulse_timer.isActive():
            self._pulse_timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        self.window().installEventFilter(self)
        self.sync_marker()

    def hideEvent(self, event):
        self.window().removeEventFilter(self)
        if self.panel._folded_menu is not None:
            self.panel._folded_menu.close()
        self._clear_hover_block()
        self._pulse_timer.stop()
        self._marker = None
        super().hideEvent(event)

    def eventFilter(self, obj, event):
        kind = event.type()
        if self._hover_blocked and kind in (QEvent.Type.MouseMove, QEvent.Type.Enter):
            pos = event.globalPosition().toPoint() if hasattr(event, 'globalPosition') else QCursor.pos()
            if not self.rect().contains(self.mapFromGlobal(pos)):
                self._clear_hover_block()
        if kind == QEvent.Type.WindowStateChange and obj is self.window():
            self.sync_marker()
        return super().eventFilter(obj, event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._marker is not None:
            attention, seed = self._marker
            painter = QPainter(self)
            _paint_status_dot(painter, self._dot_rect().center(), self.panel.window_list,
                              attention, seed)

    def initStyleOption(self, option):
        super().initStyleOption(option)
        # The popup takes the mouse grab. Keep its button lit while navigating it.
        if self.panel._folded_menu is not None:
            option.state |= QStyle.StateFlag.State_MouseOver
        elif (option.state & QStyle.StateFlag.State_MouseOver
              and not self.rect().contains(self.mapFromGlobal(QCursor.pos()))):
            # Dismissing outside the button can skip its native leave event.
            option.state &= ~QStyle.StateFlag.State_MouseOver


class _WindowNameSizeMenu(QMenu):
    """Keep the window rows visible as the user tries different sizes."""

    def mouseReleaseEvent(self, event):
        action = self.actionAt(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and action is not None:
            action.trigger()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space) and self.activeAction():
            self.activeAction().trigger()
            event.accept()
            return
        super().keyPressEvent(event)


class _WindowSwitchHover(QTimer):
    """Keep the hover anchor while the window manager transfers keyboard focus.

    macOS can consume Cmd+` before our keyDown monitor and hide the old QMenu
    before Qt reports the next active window. No mouse enter follows a
    stationary pointer, so the hover lifetime spans both popup instances.
    """

    current = None

    def __init__(self, panel):
        app = QApplication.instance()
        super().__init__(app)
        button = panel.window_menu_button
        self.anchor = QRect(button.mapToGlobal(QPoint()), button.size())
        self.menu_rect = QRect()
        self.font_menu_rect = QRect()
        self.context_return_rect = QRect()
        self._anchor_pressed = False
        self.panel = panel
        self.menu = None
        self.last_active = app.activeWindow()
        self.pending_handoff = False
        self.setTimerType(Qt.TimerType.PreciseTimer)
        self.timeout.connect(self.refresh)
        app.installEventFilter(self)
        _WindowSwitchHover.current = self
        self.start(16)

    def finish(self):
        if self.current is self:
            _WindowSwitchHover.current = None
            self.stop()
            QApplication.instance().removeEventFilter(self)
            self.deleteLater()

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind == QEvent.Type.ApplicationDeactivate:
            self.finish()
        elif self.menu and self.menu._row_context_open:
            # The secondary popup owns its clicks and Escape until it returns.
            return False
        elif kind == QEvent.Type.Show and self.menu and obj is self.menu.font_menu:
            self.font_menu_rect = obj.frameGeometry()
        elif kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            pos = event.globalPosition().toPoint()
            # The popup grabs clicks on its own button as outside clicks. Keep
            # this gesture on the button so it cannot dismiss or select a row.
            if (event.button() == Qt.MouseButton.LeftButton and self.anchor.contains(pos)
                    and self.menu and not self.menu.contains_menu_point(pos)
                    and QApplication.activePopupWidget() in (self.menu, self.menu.font_menu)):
                self._anchor_pressed = True
                return True
            if not self.menu or not self.menu.contains_menu_point(pos):
                self.finish()
        elif kind == QEvent.Type.MouseButtonRelease and self._anchor_pressed and event.button() == Qt.MouseButton.LeftButton:
            self._anchor_pressed = False
            return True
        elif kind == QEvent.Type.KeyPress:
            if self.menu and obj is self.menu.font_menu and event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Left):
                self.font_menu_rect = QRect()
            elif event.key() == Qt.Key.Key_Escape and (not self.menu or not self.menu.font_menu.isVisible()):
                self.finish()
        return False

    def follow(self, window):
        self.last_active = window
        self.panel = window.nav_panel
        self.pending_handoff = True
        if self.menu:
            menu, self.menu = self.menu, None
            self.menu_rect = menu.frameGeometry()
            menu.close()

    def refresh(self):
        if self.current is not self:
            return
        app = QApplication.instance()
        pos = QCursor.pos()
        menu = self.menu
        if menu and not sip.isdeleted(menu) and menu.isVisible():
            self.menu_rect = menu.frameGeometry()
            if menu._pressed_window is not None or menu._row_context_open:
                return
            over_menu = menu.contains_menu_point(pos)
        else:
            self.menu = None
            over_menu = self.menu_rect.contains(pos)
        # The window manager can hide the submenu before activating the new
        # window. Keep its hover area through that handoff while the pointer
        # is still there, including when it is outside the parent menu.
        # Escape can return focus to the list while the cursor is still where
        # its context menu stood. Allow the pointer to travel back to the row.
        over_context = self.context_return_rect.contains(pos)
        if not over_context:
            self.context_return_rect = QRect()
        over_font_menu = self.font_menu_rect.contains(pos)
        if not over_font_menu and (not self.menu or not self.menu.font_menu.isVisible()):
            self.font_menu_rect = QRect()
        if (sip.isdeleted(self.panel) or not self.panel._switch_on_hover
                or not (self.anchor.contains(pos) or over_menu or over_font_menu or over_context)
                or app.activeModalWidget() is not None):
            self.finish()
            if self.menu:
                self.menu.close()
            return
        active = app.activeWindow()
        if isinstance(active, main_window.MainWindow) and active is not self.last_active:
            self.last_active = active
            if active is not self.panel.window():
                self.follow(active)
        if not self.panel.window_menu_button.isVisible() or self.panel.window().isMinimized():
            self.finish()
        elif self.pending_handoff and self.menu is None and app.activePopupWidget() is None:
            # Cocoa may dismiss a popup before reporting a key-window change.
            # Only reopen for an actual handoff; retrying the old owner can
            # bring it back to the front during that transition.
            self.pending_handoff = False
            self.panel._show_folded_windows(from_hover=True)
            if over_font_menu and self.menu:
                self.menu.setActiveAction(self.menu.font_menu.menuAction())


class _WindowSwitchMenu(QMenu):
    """Keep native menu interaction while drawing the navigator's live row colors and dots."""

    _LABEL_INSET = 18  # Leave a shared checkmark column before the text.
    FONT_SIZES = (10, 11, 12, 13, 14, 16, 18, 20, 24)

    def __init__(self, panel):
        super().__init__(panel)
        self.setObjectName("windowSwitchMenu")
        self.listing = panel.window_list
        self._row_context_open = False
        self._context_window = None
        self._window_actions = QActionGroup(self)
        self._pressed_window = None
        self._press_cancelled = False
        self._press_pos = QPoint()
        self._drag_pos = None
        self.setStyleSheet(menu_qss(panel._theme) + f"""
            QMenu::item:selected {{ background-color: {panel._theme["bg_hover"]}; }}
            QMenu#windowSwitchMenu::item:exclusive {{
                padding-left: {self._LABEL_INSET}px;
                color: transparent;
            }}
            QMenu#windowSwitchMenu::indicator {{ width: 0px; height: 0px; image: none; border: none; background: transparent; }}
            QMenu#windowSwitchMenu::item:!exclusive:!non-exclusive,
            QMenu::item:non-exclusive {{
                padding: 2px 10px 2px {self._LABEL_INSET}px;
                color: {panel._theme["text_dim"]};
            }}
            QMenu::item:non-exclusive:selected {{ color: {panel._theme["text"]}; }}
            QMenu::separator {{ margin: 2px 8px; }}
        """)
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(self.listing._pulse_timer.interval())
        self._pulse_region = QRegion()
        self._pulse_timer.timeout.connect(self._paint_next_pulse)
        self.aboutToHide.connect(self._pulse_timer.stop)
        self.listing.model().dataChanged.connect(self._refresh_rows)
        self.addSeparator()
        self.font_menu = _WindowNameSizeMenu(t("window.switch_font_size"), self)
        self.addMenu(self.font_menu)
        self.font_menu.setStyleSheet(menu_qss(panel._theme))
        self.font_choices = QActionGroup(self.font_menu)
        for size in (0, *self.FONT_SIZES):
            choice = self.font_menu.addAction(f"{size} pt" if size else t("window.switch_font_auto"))
            choice.setData(size)
            choice.setCheckable(True)
            self.font_choices.addAction(choice)
        self.font_choices.triggered.connect(lambda action: panel._set_switch_font_size(action.data()))
        self.hover_action = self.addAction(t("window.switch_on_hover"))
        self.list_action = self.addAction(t("window.hide_window_list" if panel.navigator_body.isVisible()
                                            else "window.show_window_list"))
        # Resolve the inherited menu stylesheet before sizing the secondary actions.
        self.ensurePolished()
        font = QFont(self.font())
        if font.pixelSize() > 0:
            font.setPixelSize(max(1, round(font.pixelSize() * 0.82)))
        else:
            font.setPointSizeF(font.pointSizeF() * 0.82)
        self.list_action.setFont(font)
        self.hover_action.setFont(font)
        self.font_menu.menuAction().setFont(font)
        self.hover_action.setCheckable(True)
        self.hover_action.setChecked(panel._switch_on_hover)
        self.hover_action.triggered.connect(panel._set_switch_on_hover)
        panel.window_list_rebuilt.connect(self._sync_actions)
        self.apply_window_font()

    def contains_menu_point(self, pos):
        return (self.frameGeometry().contains(pos)
                or self.font_menu.isVisible() and self.font_menu.frameGeometry().contains(pos))

    def close(self):
        hover = _WindowSwitchHover.current
        if hover and hover.menu is self:
            hover.finish()
        return super().close()

    def apply_window_font(self):
        size = self.parent()._switch_font_size
        self._window_font = QFont()
        if size:
            self._window_font.setPointSize(size)
        for action in self.font_choices.actions():
            action.setChecked(action.data() == size)
        self._sync_actions()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            action = self.actionAt(event.position().toPoint())
            self._context_window = action.data() if action else None
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
            action = self.actionAt(self._press_pos)
            self._pressed_window = action.data() if action else None
            self._press_cancelled = False
            self._set_drag_pos(None)
            if self._pressed_window is not None:
                # Keep the gesture until release. Cocoa's default menu press
                # can dismiss the popup before it delivers the first drag move.
                self.setActiveAction(action)
                event.accept()
                return
        super().mousePressEvent(event)

    def _is_drag(self, pos):
        return (self._drag_pos is not None or
                (pos - self._press_pos).manhattanLength() >= QApplication.startDragDistance())

    def _drop_target(self, pos):
        action = self.actionAt(pos)
        if action is None or action.data() is None:
            return None
        rect = self.actionGeometry(action)
        after = pos.y() > rect.center().y()
        y = rect.bottom() + 1 if after else rect.top()
        return action.data(), after, QRect(rect.left() + 4, y - 1, rect.width() - 8, 2)

    def _insertion_line(self, pos):
        target = self._drop_target(pos) if pos is not None else None
        return target[2] if target is not None else QRect()

    def _set_drag_pos(self, pos):
        previous = self._insertion_line(self._drag_pos)
        self._drag_pos = pos
        current = self._insertion_line(pos)
        if current != previous:
            self.update(QRegion(previous) | QRegion(current))

    def mouseMoveEvent(self, event):
        if self._press_cancelled:
            event.accept()
            return
        pos = event.position().toPoint()
        if self._pressed_window is not None and self._is_drag(pos):
            self._set_drag_pos(pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def _move_window(self, source, target, after):
        # Resolve both rows at drop time. Windows can leave this screen mid-drag.
        rows = {self.listing.item(i).data(Qt.ItemDataRole.UserRole): i
                for i in range(self.listing.count())}
        if source in rows and target in rows:
            src, dst = rows[source], rows[target] + int(after)
            if dst not in (src, src + 1):
                self.listing.model().moveRow(QModelIndex(), src, QModelIndex(), dst)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            action = self.actionAt(event.position().toPoint())
            target, self._context_window = self._context_window, None
            event.accept()
            if target is not None and action and action.data() == target:
                panel = self.parent()
                ref = panel._window_refs.get(target)
                window = ref() if ref else None
                if window is not None and not sip.isdeleted(window):
                    title = action.text().replace('&&', '&')
                    rect = self.actionGeometry(action)
                    self.setActiveAction(action)
                    self._row_context_open = True
                    try:
                        panel._exec_window_context_menu(window, title, self.mapToGlobal(rect.topRight()),
                                                        switch_menu=self)
                    finally:
                        self._row_context_open = False
            return
        if self._pressed_window is None or event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)
        pos = event.position().toPoint()
        source = self._pressed_window
        self._pressed_window = None
        if self._press_cancelled:
            self._press_cancelled = False
            self.close()
            event.accept()
            return
        target = self._drop_target(pos)
        if not self._is_drag(pos):
            if target is not None and target[0] == source:
                action = self.actionAt(pos)
                self.close()
                action.trigger()
                event.accept()
                return
        elif target is not None:
            wid, after, _ = target
            self._move_window(source, wid, after)
        self._set_drag_pos(None)
        if not self.rect().contains(pos):
            self.close()
        event.accept()

    def keyPressEvent(self, event):
        if (self._drag_pos is not None or self._press_cancelled) and event.key() != Qt.Key.Key_Escape:
            event.accept()
            return
        super().keyPressEvent(event)

    def _sync_actions(self):
        active = self.activeAction()
        previous = {a.data(): a for a in self.actions() if a.data() is not None}
        ordered = []
        for row in range(self.listing.count()):
            item = self.listing.item(row)
            if self.parent()._resolve_window(item) is None:
                continue
            wid = item.data(Qt.ItemDataRole.UserRole)
            action = previous.pop(wid, None)
            if action is None:
                action = QAction(self)
                action.setData(wid)
                action.setCheckable(True)
                self._window_actions.addAction(action)
            action.setChecked(wid == self.listing.viewed_window_id)
            action.setFont(self._window_font)
            action.setText(item.text().replace('&', '&&'))
            ordered.append(action)

        if self._pressed_window in previous:
            # Keep the popup until release so Cocoa can finish the mouse
            # gesture, even if the source disappears and then returns.
            self._press_cancelled = True
            self._drag_pos = None
        for stale in previous.values():
            self.removeAction(stale)
            stale.deleteLater()
        for index, action in enumerate(ordered):
            current = self.actions()
            if index == len(current):
                self.addAction(action)
            elif action is not current[index]:
                self.insertAction(current[index], action)
        if active is not None and active in self.actions() and self.activeAction() is not active:
            self.setActiveAction(active)
        self.update()

    def _paint_next_pulse(self):
        self.update(self._pulse_region)

    def _refresh_rows(self, *args):
        if self.isVisible():
            self.update()

    @staticmethod
    def _draw_check(painter, rect, color):
        painter.save()
        painter.translate(rect.left() + 1, rect.top() + (rect.height() - 10) // 2)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(color, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawPolyline(QPolygonF([QPointF(1, 5.5), QPointF(3.6, 8), QPointF(9, 1.5)]))
        painter.restore()

    def paintEvent(self, event):
        super().paintEvent(event)
        items = {item.data(Qt.ItemDataRole.UserRole): item for item in
                 (self.listing.item(row) for row in range(self.listing.count()))}
        painter = QPainter(self)
        region = QRegion()
        for action in self.actions():
            rect = self.actionGeometry(action)
            if action is self.hover_action and action.isChecked() and event.region().intersects(rect):
                theme = self.parent()._theme
                color = theme['text'] if action is self.activeAction() else theme['text_dim']
                self._draw_check(painter, rect, QColor(color))
            item = items.get(action.data())
            if item is None or not self.rect().intersects(rect):
                continue
            output = _shows_output_marker(item, self.listing.viewed_window_id)
            center = QPoint(rect.right() - 14, rect.center().y())
            if output:
                region |= QRegion(QRect(center.x() - 5, center.y() - 5, 11, 11))
            if not event.region().intersects(rect):
                continue
            painter.setPen(item.foreground().color())
            if action.isChecked():
                painter.fillRect(rect, self.parent()._get_faded_bg_color(item.foreground().color().name()))
                self._draw_check(painter, rect, item.foreground().color())
            label = rect.adjusted(self._LABEL_INSET, 0, -24, 0)
            painter.setFont(action.font().resolve(self.font()))
            title = painter.fontMetrics().elidedText(item.text(), Qt.TextElideMode.ElideRight, label.width())
            painter.drawText(label, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
            if output or item.data(NAV_ATTENTION_ROLE):
                _paint_window_marker(painter, center, item, self.listing)
        if self._drag_pos is not None:
            painter.fillRect(self._insertion_line(self._drag_pos), self.listing.indicator_color)
        painter.end()
        self._pulse_region = region
        if not region.isEmpty() and not self._pulse_timer.isActive():
            self._pulse_timer.start()
        elif region.isEmpty():
            self._pulse_timer.stop()


def navigator_process_marker(pid):
    from PyQt6.QtCore import QSharedMemory
    return QSharedMemory(f'stellar-nav-{pid}')


def _configure_passive_panel(widget, *, hide_on_deactivate=True, edge_handle=False):
    """Let a floating Cocoa tool receive clicks without taking terminal focus."""
    if QApplication.platformName() != 'cocoa':
        return
    try:
        import objc
        from AppKit import NSWindowAnimationBehaviorNone, NSWindowStyleMaskNonactivatingPanel
        panel = objc.objc_object(c_void_p=int(widget.winId())).window()
        panel.setStyleMask_(panel.styleMask() | NSWindowStyleMaskNonactivatingPanel)
        if edge_handle:
            # Dock preview utilities enumerate AXWindows. Only the hover target
            # is decorative; keep the expanded navigator and its controls exposed.
            panel.setAccessibilityElement_(False)
        panel.setHidesOnDeactivate_(hide_on_deactivate)
        panel.setAnimationBehavior_(NSWindowAnimationBehaviorNone)
        # Qt creates the NSPanel before we can supply its style. AppKit sets
        # the WindowServer activation tag at construction, not on style changes.
        if panel.respondsToSelector_(b'_setPreventsActivation:'):
            panel._setPreventsActivation_(True)
    except (ImportError, AttributeError, RuntimeError):
        logger.debug("Native navigator click behavior unavailable", exc_info=True)


class _X11NavigatorFocus(QAbstractNativeEventFilter):
    """Keep a window-manager focus grab from interrupting a move or resize."""

    def __init__(self, panel):
        super().__init__()
        self.grabbed = False
        self.deferred = False
        self._settled = QTimer(panel)
        self._settled.setSingleShot(True)
        self._settled.timeout.connect(lambda: panel._sync_floating_visibility(QApplication.applicationState()))
        app = QApplication.instance()
        app.installNativeEventFilter(self)
        panel.destroyed.connect(lambda: app.removeNativeEventFilter(self))

    def nativeEventFilter(self, event_type, message):
        if event_type == b'xcb_generic_event_t':
            # xcb_focus_in_event_t / xcb_focus_out_event_t share this layout.
            event = (ctypes.c_ubyte * 9).from_address(int(message))
            kind = event[0] & 0x7f
            if kind in (9, 10):  # XCB_FOCUS_IN, XCB_FOCUS_OUT
                self.grabbed = kind == 10 and event[8] == 1  # NotifyGrab
                if self.deferred and not self.grabbed:
                    self.deferred = False
                    # Recheck after Qt has processed the native focus change.
                    self._settled.start(0)
        return False, 0


class _NavigatorMoveTitle(QLabel):
    """Move the floating navigator from its in-panel heading."""

    def __init__(self, title):
        super().__init__(title)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self._drag_offset = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
            panel = self.window()
            backend = QApplication.platformName()
            # Wayland needs the serial of the initiating pointer press.
            # On X11, move dockable panels ourselves so the WM cannot tile them
            # before the navigator can hide at the edge.
            if backend == 'xcb' and (panel._edge_tab.auto_hide or not panel.windowHandle().startSystemMove()):
                self._drag_offset = event.globalPosition().toPoint() - panel.pos()
            elif backend.startswith('wayland'):
                panel.windowHandle().startSystemMove()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            panel = self.window()
            panel._edge_tab.wait_for_visit = False
            panel.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            dragging = self._drag_offset is not None
            self._drag_offset = None
            if dragging:
                self.window()._sync_floating_visibility(QApplication.applicationState())
        super().mouseReleaseEvent(event)


_RESIZE_MARGIN = 8  # Client-side resize target and clearance around the native frame.


def _navigator_cursor_pos(screen):
    # Cocoa can round the last fractional point (e.g. 1511.984) to 1512.
    # Correct only the outer screen boundary, never a Dock or a display seam.
    pos = QCursor.pos()
    if screen is None:
        return pos
    bounds = screen.geometry()
    if (not bounds.contains(pos) and bounds.adjusted(-1, -1, 1, 1).contains(pos)
            and QApplication.screenAt(pos) is None):
        return QPoint(max(bounds.left(), min(pos.x(), bounds.right())),
                      max(bounds.top(), min(pos.y(), bounds.bottom())))
    return pos


def _navigator_work_area(screen, available=None):
    # XWayland can report a work area extending beyond the scaled screen.
    bounds = screen.geometry()
    if available is None:
        available = screen.availableGeometry()
    area = available.intersected(bounds)
    return bounds if area.isEmpty() else area


class _NavigatorResizeBorder(QWidget):
    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self._resize_drag = None
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)

    def fit_panel(self):
        rect = self.panel.rect()
        self.setGeometry(rect)
        inner = rect.adjusted(_RESIZE_MARGIN, _RESIZE_MARGIN, -_RESIZE_MARGIN, -_RESIZE_MARGIN)
        self.setMask(QRegion(rect).subtracted(QRegion(inner)))

    def _resize_edges(self, pos):
        edges = Qt.Edge(0)
        if self.panel.isMaximized() or self.panel.isFullScreen() or not self.rect().contains(pos):
            return edges
        if pos.x() < _RESIZE_MARGIN:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= self.width() - _RESIZE_MARGIN:
            edges |= Qt.Edge.RightEdge
        if pos.y() < _RESIZE_MARGIN:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= self.height() - _RESIZE_MARGIN:
            edges |= Qt.Edge.BottomEdge
        return edges

    def mousePressEvent(self, event):
        edges = self._resize_edges(event.position().toPoint())
        if edges and event.button() == Qt.MouseButton.LeftButton:
            self.panel._edge_tab.finish_title_drag()
            local_resize = QApplication.platformName() == 'xcb' and self.panel._edge_tab.auto_hide
            if local_resize or not self.panel.windowHandle().startSystemResize(edges):
                self._resize_drag = edges, event.globalPosition().toPoint(), self.panel.geometry()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._resize_drag and event.buttons() & Qt.MouseButton.LeftButton:
            edges, origin, initial = self._resize_drag
            delta = event.globalPosition().toPoint() - origin
            rect = QRect(initial)
            minimum = self.panel.minimumSize().expandedTo(self.panel.minimumSizeHint())
            if edges & Qt.Edge.LeftEdge:
                rect.setLeft(min(initial.left() + delta.x(), initial.right() - minimum.width() + 1))
            if edges & Qt.Edge.RightEdge:
                rect.setWidth(max(minimum.width(), initial.width() + delta.x()))
            if edges & Qt.Edge.TopEdge:
                rect.setTop(min(initial.top() + delta.y(), initial.bottom() - minimum.height() + 1))
            if edges & Qt.Edge.BottomEdge:
                rect.setHeight(max(minimum.height(), initial.height() + delta.y()))
            self.panel.setGeometry(rect)
            event.accept()
            return
        self._resize_drag = None
        edges = self._resize_edges(event.position().toPoint())
        if edges in (Qt.Edge.TopEdge | Qt.Edge.LeftEdge, Qt.Edge.BottomEdge | Qt.Edge.RightEdge):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif edges in (Qt.Edge.TopEdge | Qt.Edge.RightEdge, Qt.Edge.BottomEdge | Qt.Edge.LeftEdge):
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        elif edges & (Qt.Edge.LeftEdge | Qt.Edge.RightEdge):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif edges:
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            dragging = self._resize_drag is not None
            self._resize_drag = None
            if dragging:
                self.panel._sync_floating_visibility(QApplication.applicationState())
        super().mouseReleaseEvent(event)


class _HandlePreview(QWidget):
    """A mouse-transparent native preview. The original handle keeps the grab."""

    def __init__(self, tab):
        super().__init__(tab.panel, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
                         | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.NoDropShadowWindowHint)
        self.tab = tab
        self.edge = None
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setOpacity(.78)
        self.tab._paint_handle(painter, self.rect(), self.edge, preview=True)

    def eventFilter(self, obj, event):
        # The passive handle never receives keyboard focus. Intercept Escape
        # only during this gesture, before the terminal can consume it.
        kind = event.type()
        if kind in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress) and event.key() == Qt.Key.Key_Escape:
            event.accept()
            if kind == QEvent.Type.KeyPress:
                self.tab._cancel_handle_drag()
            return True
        if ((kind == QEvent.Type.ApplicationStateChange and
             QApplication.applicationState() != Qt.ApplicationState.ApplicationActive)
                or (kind == QEvent.Type.UngrabMouse and obj is self.tab)):
            self.tab._cancel_handle_drag()
        return False


class _InlineHandle(QWidget):
    """Keep an edge target in the terminal while AppKit removes its tool window."""

    def __init__(self, host, tab):
        super().__init__(host)
        self.tab = weakref.ref(tab)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(tab.accessibleName())
        host.installEventFilter(self)

    def eventFilter(self, obj, event):
        tab = self.tab()
        if tab is not None and not sip.isdeleted(tab) and event.type() in (
                QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.WindowDeactivate):
            self.hide()
            tab._inline_check.start()
        return False

    def paintEvent(self, event):
        tab = self.tab()
        if tab is not None and not sip.isdeleted(tab) and tab.docked_screen is not None:
            tab._paint_handle(QPainter(self), self.rect(), tab.docked_edge)

    def enterEvent(self, event):
        tab = self.tab()
        if (tab is None or sip.isdeleted(tab) or tab.docked_screen is None
                or tab._handle_press is not None or tab._focus_settle.isActive()):
            return
        pos = _navigator_cursor_pos(tab.docked_screen)
        if self.rect().contains(self.mapFromGlobal(pos)):
            tab._hover_reveal(pos)

    def mouseReleaseEvent(self, event):
        tab = self.tab()
        if (event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.pos())
                and tab is not None and not sip.isdeleted(tab)):
            tab.reveal()


class _NavigatorEdgeTab(QWidget):
    """A narrow, non-activating hover target on the floating panel's screen."""

    LENGTH = 72
    THICKNESS = 30
    HOVER_MARGIN = 3
    HOVER_END_MARGIN = 4
    SIDE_HOVER_BELOW = 32
    HOVER_EXIT_DELAY = 0.12

    def __init__(self, panel):
        # A native tool owned by a hidden window can disappear with its owner.
        flags = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                 | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        if QApplication.platformName() == 'xcb':
            # The handle must sit on the exact edge, outside WM placement rules.
            flags |= Qt.WindowType.X11BypassWindowManagerHint
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self._native_handle_ready = False
        self._inline = None
        self._inline_check = QTimer(self)
        self._inline_check.setSingleShot(True)
        self._inline_check.timeout.connect(self._sync_inline)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(t("window.navigator_title"))
        self.setToolTip(self.accessibleName())
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)
        panel.destroyed.connect(self._dispose)
        self.panel = panel
        self._has_attention = False
        self._output_seed = None
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(80)
        self._pulse_timer.timeout.connect(self._update_marker)
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(180)
        self._fade.valueChanged.connect(self._update_marker)
        self._click_animation = QVariantAnimation(self)
        self._click_animation.setDuration(150)
        self._click_animation.setStartValue(float(_MARKER_RADIUS))
        self._click_animation.setKeyValueAt(0.35, _MARKER_RADIUS * 0.7)
        self._click_animation.setEndValue(float(_MARKER_RADIUS))
        self._click_animation.valueChanged.connect(self._update_marker)
        self._drag_sizes = None
        self._drag_resize_flag = 0
        self._remove_title_monitor = None
        self._drag_dock = None
        self._edge_guide = QWidget(panel, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                                   | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
                                   | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.NoDropShadowWindowHint)
        self._edge_guide.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._edge_guide.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self._edge_guide.setStyleSheet("background-color: #378bff; border: 0;")
        self._hover_origin = None
        self._outside_since = None
        self._cocoa_list_visit = False
        self._stow_pointer = None
        self._reveal_on_activate = False
        self._native_mouse_buttons = None
        self._drag_settled = QTimer(self)
        self._drag_settled.setSingleShot(True)
        self._drag_settled.timeout.connect(self._check_drag_release)
        # Wayland places these top-level tools itself. Their requested Qt
        # coordinates cannot locate either the panel or its separate handle.
        self.supports_edge_docking = WindowNavigatorPanel.supports_screen_edge_hiding()
        self.auto_hide = True
        self.wait_for_visit = False
        self.docked_screen = None
        self._companion = None
        self._screen_settle = QTimer(self)
        self._screen_settle.setSingleShot(True)
        self._screen_settle.timeout.connect(self._settle_screen)
        self.docked_edge = None
        self.last_docked_edge = None
        self.side_handle = None  # (edge, release height relative to the frame)
        self.revealed_anchor = None
        self._reveal_client_position = None
        self._restore_x11_reveal = False
        self._placement_timer = QTimer(self)
        self._placement_timer.setSingleShot(True)
        self._placement_timer.timeout.connect(self._finish_reveal_placement)
        self.timer = QTimer(self)
        self.timer.setInterval(32)  # Fallback for native title bars and inactive tool windows.
        self.timer.timeout.connect(self.check_pointer)
        self.hover_timer = QTimer(self)
        self.hover_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.hover_timer.timeout.connect(self._poll_edge)
        self._click_monitor = None
        self._background_hover = False
        self._background_hover_blocked = False
        self._blocked_hover_rect = None
        self._background_reveal = QTimer(self)
        self._background_reveal.setSingleShot(True)
        self._background_reveal.setInterval(200)
        self._background_reveal.timeout.connect(lambda: self.sync_background_visibility(confirm_reveal=True))
        self._background_settle = QTimer(self)
        self._background_settle.setSingleShot(True)
        self._background_settle.timeout.connect(self._recheck_background_order)
        self._background_timer = QTimer(self)
        self._background_timer.setInterval(750)
        self._background_timer.timeout.connect(self.sync_background_visibility)
        self._last_pointer = QPoint()
        self._handle_retries = 0
        self._handle_visible_since = None
        self._last_restore = None
        self._restore_retried = False
        self._focus_recovery_pending = False
        self._focus_recovery_used = False
        self._waiting_for_input = False
        self._focus_settle = QTimer(self)
        self._focus_settle.setSingleShot(True)
        self._focus_settle.setInterval(500)
        self._focus_settle.timeout.connect(self._finish_focus_change)
        self._visibility_check = QTimer(self)
        self._visibility_check.setSingleShot(True)
        self._visibility_check.setInterval(650)
        self._visibility_check.timeout.connect(self._check_native_visibility)
        self._handle_recheck = QTimer(self)
        self._handle_recheck.setSingleShot(True)
        self._handle_recheck.setInterval(1600)
        self._handle_recheck.timeout.connect(self._recheck_stowed_handle)
        self._edge_wake = QTimer(self)
        self._edge_wake.setInterval(120)
        self._edge_wake.timeout.connect(self._check_edge_wake)
        self._health_timer = QTimer(self)
        self._health_timer.setSingleShot(True)
        self._health_timer.timeout.connect(self._check_handle_health)
        self._rebuilt_handle = False
        self._handle_preview = _HandlePreview(self)
        self._handle_press = None
        self._handle_dragging = False
        self._drag_screen = None
        self._manual_fraction = None
        self._highlight = QTimer(self)
        self._highlight.setSingleShot(True)
        self._highlight.timeout.connect(self.update)
        self._failure_button = None
        self._screen_positions = {}
        self._saved_display = None
        self._display_keys = {}
        self._return_display = None
        self._last_health = time.time()
        self._wake_observers = []
        self._native_recovery_times = {}
        app = QApplication.instance()
        app.screenRemoved.connect(self.screen_removed)
        app.screenAdded.connect(self._screen_added)
        app.primaryScreenChanged.connect(self._queue_screen_check)
        app.applicationStateChanged.connect(self._application_state_changed)
        if QApplication.platformName() == 'cocoa':
            app.focusWindowChanged.connect(self._queue_inline_check)
            try:
                from AppKit import NSEvent, NSWorkspace
                from Foundation import NSOperationQueue
                center = NSWorkspace.sharedWorkspace().notificationCenter()
                for name in ('NSWorkspaceDidWakeNotification', 'NSWorkspaceSessionDidBecomeActiveNotification',
                             'NSWorkspaceActiveSpaceDidChangeNotification'):
                    observer = center.addObserverForName_object_queue_usingBlock_(
                        name, None, NSOperationQueue.mainQueue(), self._resume_display)
                    self._wake_observers.append((center, observer))
                self._native_mouse_buttons = NSEvent.pressedMouseButtons
                app.aboutToQuit.connect(self.stop_title_press_monitor)
                app.aboutToQuit.connect(self._stop_background_checks)
            except ImportError:
                pass

    def _resume_display(self, notification=None):
        if sip.isdeleted(self) or self.docked_screen is None or sip.isdeleted(self.panel):
            return
        self._cancel_handle_drag()
        self._last_health = time.time()
        self._queue_screen_check()
        if QApplication.applicationState() == Qt.ApplicationState.ApplicationActive:
            self._visibility_check.start()
            self._health_timer.start(1800)

    def _clear_failure(self):
        button, self._failure_button = self._failure_button, None
        if button is not None and not sip.isdeleted(button):
            button.hide()
            button.deleteLater()

    def _offer_reset(self):
        if self._failure_button is not None and not sip.isdeleted(self._failure_button):
            return
        window = self.panel._viewed_window()
        if window is None or not hasattr(window, 'statusBar'):
            return
        button = QToolButton(window)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setText(t('window.handle_missing') + ' · ' + t('window.reset_handle'))
        button.clicked.connect(window._reset_navigator_handle)
        window.statusBar().addPermanentWidget(button)
        self._failure_button = button

    def _watch_missing_handle(self):
        if not self._edge_wake.isActive() and self.docked_screen is not None:
            self._last_pointer = _navigator_cursor_pos(self.docked_screen)
            self._edge_wake.start()

    def _check_edge_wake(self):
        screen = self.docked_screen
        if (screen is None or sip.isdeleted(screen) or sip.isdeleted(self.panel)
                or QApplication.applicationState() != Qt.ApplicationState.ApplicationActive
                or self.hover_timer.isActive()):
            self._edge_wake.stop()
            return
        previous, self._last_pointer = self._last_pointer, _navigator_cursor_pos(screen)
        if (self._focus_settle.isActive() or self._screen_settle.isActive()
                or self.isMinimized() or self.panel.isMinimized()
                or self._expected_strip.contains(previous)
                or not self._expected_strip.contains(self._last_pointer)
                or self.mouse_buttons_down() or QApplication.activePopupWidget()
                or QApplication.activeModalWidget()):
            return
        self._hover_origin = self._last_pointer
        self.reveal()

    def _check_handle_health(self):
        """Check a settled workspace even when the compositor sent no expose event."""
        screen = self.docked_screen
        if screen is None or sip.isdeleted(self.panel):
            return
        if QApplication.applicationState() != Qt.ApplicationState.ApplicationActive:
            return  # Reactivation schedules another check.
        # A long wall-clock gap catches suspend/resume without platform hooks.
        now = time.time()
        if now - self._last_health > 15:
            self._resume_display()
            return
        self._last_health = now
        self._health_timer.start(6000)
        if (self._focus_settle.isActive() or self._screen_settle.isActive()
                or self._handle_recheck.isActive() or self.panel.isVisible()
                or self.panel.isMinimized() or self.isMinimized()
                or QApplication.activePopupWidget() or QApplication.activeModalWidget()
                or self.mouse_buttons_down()):
            # A menu or mouse press at the recovery deadline should not
            # postpone an already missing handle by another full interval.
            if self._waiting_for_input:
                self._health_timer.start(1000)
            return
        if screen not in QApplication.screens():
            self._queue_screen_check()
            return
        if self.geometry() != self._expected_strip:
            logger.info("Navigator handle moved from %s edge, restoring anchor", self.docked_edge)
            self.place_on_edge(screen.availableGeometry())
        # WindowServer can change presentation without a Qt expose event.
        if QApplication.platformName() == 'cocoa':
            self._queue_inline_check()
        missing_surface = self.windowHandle() is None
        visible = self.isVisible() and not missing_surface
        if QApplication.platformName() == 'cocoa' and not missing_surface:
            try:
                import objc
                from AppKit import NSApplication
                native = objc.objc_object(c_void_p=int(self.winId())).window()
                if (NSApplication.sharedApplication().isHidden() or
                        (native is not None and (native.isMiniaturized() or not native.isOnActiveSpace()))):
                    return
                missing_surface = native is None
                visible = visible and not missing_surface and native.isVisible()
            except (ImportError, AttributeError, RuntimeError):
                logger.debug("Navigator native health unavailable", exc_info=True)
        if visible:
            if self._rebuilt_handle or self._waiting_for_input:
                logger.info("Navigator handle visible again on %s edge", self.docked_edge)
            self._rebuilt_handle = False
            self._clear_failure()
            self._stop_input_recovery()
            if not self.hover_timer.isActive():
                self._sync_hover_timer()
            return
        if not self.hover_timer.isActive():
            self._watch_missing_handle()
        if self._rebuilt_handle:
            self._offer_reset()
            return  # No periodic ordering fight if the window manager refuses.
        if not missing_surface and not self._waiting_for_input and self._handle_retries < 2:
            if self.isVisible():
                self._check_native_visibility()
            else:
                self.check_edge_hover()
            return
        # Keep the QWidget, its signals, and the panel alive. Only replace
        # the lost native surface, outside any show/hide or input callback.
        self._rebuilt_handle = True
        logger.warning("Recreating navigator handle on %s edge after failed recovery (Qt visible=%s)",
                       self.docked_edge, self.isVisible())
        self.hover_timer.stop()
        self.hide()
        self.destroy()
        self._native_handle_ready = False
        self.place_on_edge(screen.availableGeometry())
        self._stow_pointer = _navigator_cursor_pos(screen)
        self._show_at_edge(self)
        if self.isVisible():
            self._sync_hover_timer()
        else:
            self._watch_missing_handle()
        self._health_timer.start(1500)

    def _wait_for_input(self):
        if self._waiting_for_input:
            return
        # The health or focus check can exhaust the retry budget before
        # the queued exposure check fires. Leave only the quiet recheck.
        self._visibility_check.stop()
        self._waiting_for_input = True
        QApplication.instance().installEventFilter(self)
        # Workspace restoration can outlast both fast retries. Allow one
        # quiet check for the passive handle only, never a repeating raise.
        if self.docked_screen is not None:
            self._handle_recheck.start()
            self._health_timer.start(4500)
            if not self.hover_timer.isActive():
                self._watch_missing_handle()

    def _recheck_stowed_handle(self):
        if (not self._waiting_for_input or self.docked_screen is None
                or sip.isdeleted(self.panel) or self._focus_settle.isActive()
                or QApplication.applicationState() != Qt.ApplicationState.ApplicationActive
                or self.isMinimized() or self.panel.isMinimized()):
            return
        if not self.isVisible() or not self.hover_timer.isActive():
            self._stow_pointer = _navigator_cursor_pos(self.docked_screen)
            if not self.isVisible():
                self._show_at_edge(self)
                if self.isVisible() and self.docked_screen is not None:
                    # A show may last only one frame. Keep the fallback armed
                    # until the native window has stayed visible.
                    self._sync_hover_timer()
                    self._visibility_check.start()
                return
            self._sync_hover_timer()
        self._check_native_visibility(settled_handle=True)

    def _stop_input_recovery(self):
        if self._waiting_for_input:
            self._waiting_for_input = False
            self._handle_recheck.stop()
            QApplication.instance().removeEventFilter(self)

    def _queue_inline_check(self, *_):
        if self.docked_screen is not None or self._inline is not None:
            self._inline_check.start()

    def _clear_inline(self):
        child, self._inline = self._inline, None
        if child is not None and not sip.isdeleted(child):
            child.parentWidget().removeEventFilter(child)
            child.hide()
            child.deleteLater()

    def _handle_presented(self):
        handle = self.windowHandle()
        if not self.isVisible() or handle is None or not handle.isExposed():
            return False
        if QApplication.platformName() != 'cocoa':
            return True
        # During Stage Manager transitions an exposed NSWindow may be
        # transparent or still positioned offstage. Query only our own strip.
        try:
            import objc
            from Quartz import CGWindowListCopyWindowInfo, kCGWindowListOptionIncludingWindow
            native = objc.objc_object(c_void_p=int(self.winId())).window()
            if native is None or not native.isVisible() or native.alphaValue() <= 0:
                return False
            windows = CGWindowListCopyWindowInfo(kCGWindowListOptionIncludingWindow, native.windowNumber())
            if windows is None:
                return True  # WindowServer unavailable, keep Qt's exposure result.
            if not windows or not windows[0].get('kCGWindowIsOnscreen'):
                return False
            bounds = windows[0]['kCGWindowBounds']
            frame = QRectF(bounds['X'], bounds['Y'], bounds['Width'], bounds['Height']).toAlignedRect()
            return (windows[0].get('kCGWindowAlpha', 1) > 0
                    and frame.adjusted(-1, -1, 1, 1).contains(self._expected_strip))
        except (ImportError, AttributeError, RuntimeError, KeyError, TypeError, ValueError):
            logger.debug("Navigator presentation check unavailable", exc_info=True)
            return True

    def _sync_inline(self):
        host = QApplication.activeWindow()
        if (self.docked_screen is None or sip.isdeleted(self.panel) or self.panel.isVisible()
                or QApplication.applicationState() != Qt.ApplicationState.ApplicationActive
                or not isinstance(host, main_window.MainWindow) or not host.isVisible() or host.isMinimized()):
            self._clear_inline()
            return
        # Never put an overlay on a different screen or over another app.
        rect = QRect(host.mapFromGlobal(self._expected_strip.topLeft()), self._expected_strip.size())
        if not host.rect().contains(rect) or self._handle_presented():
            self._clear_inline()
            return
        if self._inline is None or sip.isdeleted(self._inline) or self._inline.parentWidget() is not host:
            self._clear_inline()
            self._inline = _InlineHandle(host, self)
        self._inline.setGeometry(rect)
        self._inline.raise_()
        self._inline.show()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Expose and obj is self.windowHandle():
            self._queue_inline_check()
        if self._waiting_for_input:
            # A real interaction can recover immediately, even while the
            # passive handle is waiting for workspace restoration to settle.
            if (event.type() in (QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel)
                    and QApplication.applicationState() == Qt.ApplicationState.ApplicationActive):
                self._stop_input_recovery()
                self._native_recovery_times.clear()
                self._focus_recovery_pending = True
                self._visibility_check.start()
            return False
        # AppKit may order a tool out without a QWidget hide event. A covered
        # window also loses exposure, so confirm native visibility after settling.
        if event.type() == QEvent.Type.Show or (event.type() == QEvent.Type.Expose and not obj.isExposed()):
            self._visibility_check.start()
        return False

    def _check_native_visibility(self, *, settled_handle=False):
        if (sip.isdeleted(self.panel) or self._focus_settle.isActive()
                or QApplication.applicationState() != Qt.ApplicationState.ApplicationActive
                or QApplication.platformName() != 'cocoa'):
            return
        self._queue_inline_check()
        # Rapid stage switches can leave Qt itself hidden with both pointer
        # timers stopped. Reconcile the requested mode before inspecting AppKit.
        if self._focus_recovery_pending:
            self._focus_recovery_pending = False
            if self.panel.navigator_visible() and not self.panel.isMinimized():
                self._focus_recovery_used = True
                self._last_restore = time.monotonic()
                self.panel._sync_floating_visibility(Qt.ApplicationState.ApplicationActive)
                return
        surface = self if self.docked_screen is not None else self.panel
        if not surface.isVisible() or surface.isMinimized():
            return
        # During workspace restoration Qt exposure can lag AppKit's ordering.
        # This is a settled, one-shot check, not part of the hover poll.
        if surface.windowHandle() is None:
            return
        try:
            import objc
            from AppKit import NSApplication
            native = objc.objc_object(c_void_p=int(surface.winId())).window()
            if (native is None or not native.isOnActiveSpace()
                    or native.isMiniaturized() or NSApplication.sharedApplication().isHidden()):
                return
            if native.isVisible():
                if surface is self and self.hover_timer.isActive():
                    self._stop_input_recovery()
                return
            # Opening the rest of the workspace may undo the first recovery.
            # Limit automatic ordering per surface, then wait for user input.
            now = time.monotonic()
            kind = "handle" if surface is self else "panel"
            recent = [at for at in self._native_recovery_times.get(kind, ()) if now - at < 5]
            if not settled_handle and (len(recent) >= 2 or self._waiting_for_input):
                self._wait_for_input()
                return
            self._native_recovery_times[kind] = [*recent, now]
            native.orderFront_(None)
            # A rejected order need not generate another expose event.
            self._visibility_check.start()
            logger.info("Navigator %s ordered out by AppKit, attempt %d in 5s, visible: %s",
                        kind, len(recent) + 1, native.isVisible())
        except (ImportError, AttributeError, RuntimeError):
            logger.debug("Native navigator visibility check unavailable", exc_info=True)

    def _application_state_changed(self, state):
        if QApplication.platformName() == 'cocoa':
            self._queue_inline_check()
        if sip.isdeleted(self.panel):
            return
        # On macOS a tool being ordered in can itself trigger another pair
        # of activation events. Never reorder it inside a rapid sequence.
        if QApplication.platformName() == 'cocoa':
            active = state == Qt.ApplicationState.ApplicationActive
            now = time.monotonic()
            if self._focus_settle.isActive() or (
                    active and self._last_restore is not None and now - self._last_restore < 0.25):
                self._focus_settle.start()
                # Measure the quiet interval from the last activation burst.
                if self._handle_recheck.isActive():
                    self._handle_recheck.start()
                self.timer.stop()
                self.hover_timer.stop()
                self._stop_background_checks()
                # Defer ordering in, but never leave a stale handle above
                # another app while waiting for the activation burst to end.
                if not active and self.docked_screen is not None and self.isVisible():
                    self.hide()
                return
            if active:
                self._stop_input_recovery()
                self._last_restore = now
                self._restore_retried = False
                self._focus_recovery_pending = False
                self._focus_recovery_used = False
        self.panel._sync_floating_visibility(state)

    def _finish_focus_change(self):
        if sip.isdeleted(self.panel):
            return
        # A second burst can be a real user switch or feedback from ordering
        # the panel in. Allow one final check after a longer quiet interval.
        state = QApplication.applicationState()
        if state == Qt.ApplicationState.ApplicationActive:
            # A health deadline may have expired while inactive. Even when
            # reordering is throttled, keep the in-window fallback alive.
            if self.docked_screen is not None and not self._health_timer.isActive():
                self._health_timer.start(2500)
            if self._restore_retried:
                if not self._focus_recovery_used:
                    self._focus_recovery_pending = True
                    self._visibility_check.start()
                elif self.panel.navigator_visible() and not self._waiting_for_input:
                    self._wait_for_input()
                    logger.warning("Navigator waiting for input after repeated focus changes")
                return
            self._restore_retried = True
            self._last_restore = time.monotonic()
        self.panel._sync_floating_visibility(state)

    def _dispose(self):
        for center, observer in self._wake_observers:
            center.removeObserver_(observer)
        self._wake_observers.clear()
        # This top-level handle outlives the panel until its deferred delete.
        self.timer.stop()
        self.hover_timer.stop()
        self._drag_settled.stop()
        self._focus_settle.stop()
        self.stop_title_press_monitor()
        self.dismiss()
        self.deleteLater()

    def stop_title_press_monitor(self):
        if self._remove_title_monitor is not None:
            self._remove_title_monitor()
            self._remove_title_monitor = None

    def start_title_press_monitor(self):
        if self._native_mouse_buttons is None or self._remove_title_monitor is not None:
            return
        import objc
        from AppKit import (NSEvent, NSEventMaskLeftMouseDown, NSEventMaskLeftMouseUp, NSEventMaskLeftMouseDragged,
                            NSEventTypeLeftMouseDown, NSEventTypeLeftMouseUp, NSEventModifierFlagControl, NSWindowCloseButton,
                            NSWindowMiniaturizeButton, NSWindowStyleMaskResizable, NSWindowZoomButton)

        tab_ref = weakref.ref(self)

        list_pressed = False

        def on_press(event):
            nonlocal list_pressed
            tab = tab_ref()
            if tab is None or sip.isdeleted(tab) or sip.isdeleted(tab.panel) or not tab.panel.isVisible():
                return event
            down = event.type() == NSEventTypeLeftMouseDown
            up = event.type() == NSEventTypeLeftMouseUp
            if down:
                list_pressed = False
            elif not list_pressed:
                return event
            source = event.window()
            window = objc.objc_object(c_void_p=int(tab.panel.winId())).window()
            if source != window and not list_pressed:
                return event
            point = event.locationInWindow()
            if source != window:
                screen_point = source.convertPointToScreen_(point) if source else point
                point = window.convertPointFromScreen_(screen_point)
            viewport = tab.panel.window_list.viewport()
            local = window.contentView().convertPoint_fromView_(point, None)
            pos = viewport.mapFrom(tab.panel, QPointF(local.x, local.y))
            if down:
                # A second press starts a new gesture even during drop settling.
                tab.finish_title_drag()
                list_pressed = (viewport.isVisible() and viewport.isEnabled()
                                and not event.modifierFlags() & NSEventModifierFlagControl
                                and not QApplication.activePopupWidget() and not QApplication.activeModalWidget()
                                and tab.panel.childAt(QPoint(int(local.x), int(local.y))) is viewport)
            if list_pressed:
                # Dispatch the list gesture before Cocoa makes the tool window key.
                # Keep all three phases together so drag/drop still belongs to Qt.
                kind = QEvent.Type.MouseMove
                if down:
                    kind = QEvent.Type.MouseButtonDblClick if event.clickCount() == 2 else QEvent.Type.MouseButtonPress
                elif up:
                    kind = QEvent.Type.MouseButtonRelease
                    list_pressed = False
                left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
                mouse = QMouseEvent(kind, pos, viewport.mapToGlobal(pos),
                                    left if down or up else none, none if up else left,
                                    QApplication.queryKeyboardModifiers())
                QApplication.sendEvent(viewport, mouse)
                return None
            if not down:
                return event
            frame = window.frame()
            content_height = window.contentRectForFrameRect_(frame).size.height
            in_title = (content_height <= point.y < frame.size.height - 3
                        and 3 <= point.x < frame.size.width - 3)
            if not in_title or event.clickCount() != 1 or not window.styleMask() & NSWindowStyleMaskResizable:
                return event
            for kind in (NSWindowCloseButton, NSWindowMiniaturizeButton, NSWindowZoomButton):
                button = window.standardWindowButton_(kind)
                if button and button.hitTest_(button.superview().convertPoint_fromView_(point, None)):
                    return event
            # Window managers can decide to tile on mouse-down, before Qt's first move.
            # Opt out for this gesture while leaving the native title bar draggable.
            tab.guard_title_drag(moved=False)
            if tab._drag_sizes is not None:
                tab._drag_resize_flag = NSWindowStyleMaskResizable
                window.setStyleMask_(window.styleMask() & ~NSWindowStyleMaskResizable)
            return event

        mask = NSEventMaskLeftMouseDown | NSEventMaskLeftMouseUp | NSEventMaskLeftMouseDragged
        monitor = NSEvent.addLocalMonitorForEventsMatchingMask_handler_(mask, on_press)
        self._remove_title_monitor = lambda: NSEvent.removeMonitor_(monitor)

    def guard_title_drag(self, *, moved=True):
        # macOS window managers may tile the panel on drop, after the last
        # user move. Keep the dragged size until that placement has settled.
        if self._native_mouse_buttons is None:
            return
        if self._drag_sizes is None:
            import objc
            window = objc.objc_object(c_void_p=int(self.panel.winId())).window()
            if window.inLiveResize() or self.panel.isMaximized() or self.panel.isFullScreen():
                return
            self._drag_sizes = window, window.contentMinSize(), window.contentMaxSize()
            size = window.contentRectForFrameRect_(window.frame()).size
            window.setContentMinSize_(size)
            window.setContentMaxSize_(size)
        self._drag_geometry = self.panel.geometry()
        # Only a move can arm a drop. Clicking a docked title bar should leave it open.
        self._set_drop_target(self.edge() if moved else None)
        self._released = False
        self._drag_settled.start(60)

    @staticmethod
    def _horizontal_panel_span(frame, area):
        width = min(frame.width(), area.width())
        left = max(area.left(), min(frame.left(), area.right() - width + 1))
        return left, width

    def _set_drop_target(self, edge):
        if edge is None:
            self._drag_dock = None
            self._edge_guide.hide()
            return
        screen, frame = self.panel.screen(), self.panel.frameGeometry()
        self._drag_dock = (screen, edge, frame)
        area = _navigator_work_area(screen)
        strip = frame.intersected(area)
        if edge in ('top', 'bottom'):
            x, width = self._horizontal_panel_span(frame, area)
            strip.setWidth(width)
            strip.moveLeft(x)
            strip.setHeight(5)
            if edge == 'top':
                strip.moveTop(area.top())
            else:
                strip.moveBottom(area.bottom())
        else:
            strip.setWidth(5)
            if edge == 'left':
                strip.moveLeft(area.left())
            else:
                strip.moveRight(area.right())
        self._edge_guide.setGeometry(strip)
        if not self._edge_guide.isVisible():
            self._edge_guide.show()

    def _check_drag_release(self):
        if self._native_mouse_buttons() & 1:
            self._drag_settled.start(60)
        elif self.stow_dropped_panel():
            return
        elif not self._released:
            # Give a pending tile request time to arrive even after a long hold.
            self._released = True
            self._drag_settled.start(180)
        else:
            self.finish_title_drag()

    def finish_title_drag(self):
        self._set_drop_target(None)
        if self._drag_sizes is None:
            return
        window, minimum, maximum = self._drag_sizes
        self._drag_sizes = None
        self._drag_settled.stop()
        if self._drag_resize_flag:
            window.setStyleMask_(window.styleMask() | self._drag_resize_flag)
            self._drag_resize_flag = 0
        window.setContentMinSize_(minimum)
        window.setContentMaxSize_(maximum)
        if self.panel.isVisible() and not (self.panel.isFullScreen() or self.panel.isMinimized()):
            if self.panel.isMaximized():
                self.panel.showNormal()
            if self.panel.geometry() != self._drag_geometry:
                self.panel.setGeometry(self._drag_geometry)
            self.arm()

    def stow_dropped_panel(self):
        if not self._drag_dock or not self.auto_hide or self.mouse_buttons_down() or not self.panel.isVisible():
            return False
        screen, edge, _ = self._drag_dock
        self._set_drop_target(None)
        if self.panel.screen() is not screen or self.edge(use_anchor=False) != edge:
            # The window manager may deliver the last move after the button-up.
            if self._drag_sizes and self.panel.geometry().size() == self._drag_geometry.size():
                self._drag_geometry = self.panel.geometry()
            return False
        self.stow(screen, edge, self.panel.frameGeometry(), dropped=True)
        return True

    def mouse_buttons_down(self):
        # A title-bar release over the macOS menu bar may never reach Qt.
        if self._native_mouse_buttons:
            return self._native_mouse_buttons()
        return QApplication.mouseButtons()

    def _sync_hover_timer(self):
        if (self.docked_screen is not None and not self._focus_settle.isActive()
                and QApplication.applicationState() == Qt.ApplicationState.ApplicationActive):
            self._last_pointer = _navigator_cursor_pos(self.docked_screen)
            self.hover_timer.setInterval(16)
            self.hover_timer.start()
        else:
            self.hover_timer.stop()

    def _poll_edge(self):
        if self.docked_screen is None or sip.isdeleted(self.docked_screen):
            self.hover_timer.stop()
            return
        if QApplication.applicationState() != Qt.ApplicationState.ApplicationActive:
            self.check_edge_hover()
            return
        if self._handle_press is not None:
            # A popup or the system can consume mouse-up without sending
            # UngrabMouse. Give an in-flight release time to commit its drop.
            held = bool(QApplication.mouseButtons() & Qt.MouseButton.LeftButton)
            if self._native_drag_press:
                held = held and bool(self._native_mouse_buttons() & 1)
            if held:
                self._release_missing_since = None
            elif self._release_missing_since is None:
                self._release_missing_since = time.monotonic()
            elif time.monotonic() - self._release_missing_since >= .08:
                self._cancel_handle_drag()
                self._stow_pointer = _navigator_cursor_pos(self.docked_screen)
        pos = _navigator_cursor_pos(self.docked_screen)
        # Native enter events also wake the fast path on a sudden approach.
        near = self.geometry().adjusted(-140, -140, 140, 140).contains(pos)
        interval = 16 if near else 100
        if self.hover_timer.interval() != interval:
            self.hover_timer.setInterval(interval)
        if not near and pos == self._last_pointer and self.isVisible() and not self._handle_retries:
            return
        self.check_edge_hover(pos)

    def check_edge_hover(self, pos=None):
        if self.docked_screen is None or self._focus_settle.isActive():
            return
        state = QApplication.applicationState()
        if state != Qt.ApplicationState.ApplicationActive:
            # Inactive Cocoa tools may receive no enter event. Only the
            # visible handle itself is a target, never the extended edge.
            if (state != Qt.ApplicationState.ApplicationInactive or not self._background_timer.isActive()
                    or not self.isVisible() or self._handle_press is not None or self._reveal_on_activate):
                return
            if pos is None:
                pos = _navigator_cursor_pos(self.docked_screen)
            if not self.geometry().contains(pos):
                self._background_hover_blocked = False
                self._blocked_hover_rect = None
                self._stow_pointer = None
            elif not self._background_hover_blocked:
                self._hover_reveal(pos)
            return
        # A focus burst may synchronize visibility more than once before
        # this first foreground poll can process the pending visit.
        self._blocked_hover_rect = None
        if not self.isVisible():
            self._handle_visible_since = None
            # A native window manager may keep rejecting a show. Do not
            # raise a hidden window at the 16 ms pointer polling frequency.
            if self._handle_retries >= 2:
                self.hover_timer.stop()
                if QApplication.platformName() == 'cocoa':
                    self._wait_for_input()
                else:
                    self._watch_missing_handle()
                return
            self._handle_retries += 1
            # Restoring a handle under a stationary cursor is not a fresh visit.
            self._stow_pointer = _navigator_cursor_pos(self.docked_screen)
            self._show_at_edge(self)
            logger.info("Navigator handle hidden by Qt, attempt %d, visible: %s",
                        self._handle_retries, self.isVisible())
            if (self._focus_settle.isActive() or not self.isVisible() or self.docked_screen is None
                    or QApplication.applicationState() != Qt.ApplicationState.ApplicationActive):
                return
            self._sync_hover_timer()
        elif self._handle_retries:
            # A single visible frame can be part of a show/hide oscillation.
            # Require sustained visibility before allowing another recovery.
            now = time.monotonic()
            if self._handle_visible_since is None:
                self._handle_visible_since = now
            elif now - self._handle_visible_since >= 0.5:
                self._handle_retries = 0
        if pos is None:
            pos = _navigator_cursor_pos(self.docked_screen)
        previous, self._last_pointer = self._last_pointer, pos
        screen = self.docked_screen
        if screen is None or not screen.geometry().contains(pos):
            self._stow_pointer = None
            return
        # Allow overshooting the top handle into the menu bar. The Dock can
        # occupy any of the other three edges and must keep its own hover area.
        work = _navigator_work_area(screen)
        crossed_from_work = (self.docked_edge == 'top' and work.contains(previous)
                             and pos.y() < work.top() and work.left() <= pos.x() <= work.right())
        if ((not work.contains(pos) and not crossed_from_work)
                or not self.in_hover_target(pos, self.docked_edge, crossed_from_work)):
            # Even a one-point exit makes the next approach a new visit.
            self._stow_pointer = None
            return
        handle = self.geometry()
        on_button = handle.contains(pos)
        if self._stow_pointer is not None:
            distance = (pos - self._stow_pointer).manhattanLength()
            if distance >= (1 if on_button else 4):
                self._stow_pointer = None
        if self._handle_press is not None or self._stow_pointer is not None:
            return
        self._hover_reveal(pos)

    def in_hover_target(self, pos, edge, allow_overshoot=False):
        handle = self.geometry()
        margin = self.HOVER_MARGIN
        end = self.HOVER_END_MARGIN
        if edge in ('left', 'right'):
            target = handle.adjusted(-margin if edge == 'right' else 0, -end,
                                     margin if edge == 'left' else 0, self.SIDE_HOVER_BELOW)
        else:
            top_margin = margin if edge == 'bottom' or allow_overshoot else 0
            target = handle.adjusted(-end, -top_margin, end,
                                     margin if edge == 'top' else 0)
        return target.contains(pos)

    def _in_marker_slot(self, point, *, approaching=False):
        delta = QPointF(point) - self._marker_center()
        if approaching:
            # Let a slow pointer reach the dot from the desktop without first
            # opening the panel. Keep this path only as wide as the dot itself.
            if self.docked_edge in ('left', 'right'):
                inward = delta.x() if self.docked_edge == 'left' else -delta.x()
                along = delta.y()
            else:
                inward = delta.y() if self.docked_edge == 'top' else -delta.y()
                along = delta.x()
            if inward > 0 and abs(along) <= _MARKER_RADIUS:
                return True
        # Leave six points of click tolerance around the four-point dot.
        return QPointF.dotProduct(delta, delta) <= (_MARKER_RADIUS + 6) ** 2

    def _hover_reveal(self, pos):
        point = self.mapFromGlobal(pos)
        if (self._has_attention or self._output_seed is not None) and self._in_marker_slot(point, approaching=True):
            return
        # Showing a handle under the stationary release point sends an enter event.
        if self._stow_pointer is not None and (pos - self._stow_pointer).manhattanLength() < 4:
            return
        if not (self.mouse_buttons_down() or QApplication.activePopupWidget() or QApplication.activeModalWidget()):
            self._hover_origin = pos
            self.reveal()

    def edge(self, *, use_anchor=True):
        screen = self.panel.screen()
        if (not self.supports_edge_docking or not self.auto_hide or not screen or not self.panel.isVisible()
                or self.panel.isMinimized() or self.panel.isMaximized() or self.panel.isFullScreen()):
            return None
        if use_anchor and self.revealed_anchor and self.revealed_anchor[0] is screen:
            return self.revealed_anchor[1]
        return self._edge_for_frame(self.panel.frameGeometry(), _navigator_work_area(screen))

    def _edge_for_frame(self, frame, area):
        if not frame.intersects(area):
            return None
        distances = {'top': frame.top() - area.top(), 'left': frame.left() - area.left(),
                     'right': area.right() - frame.right(), 'bottom': area.bottom() - frame.bottom()}
        edge = min(distances, key=distances.get)
        # A corner has two equally valid destinations. Preserve the user's side
        # across restarts, allowing for fractional native frame rounding.
        previous = self.last_docked_edge
        if previous and abs(distances[previous]) <= 2 and abs(distances[edge]) <= 2:
            return previous
        return edge if distances[edge] <= 10 else None

    def arm(self):
        if (QApplication.applicationState() == Qt.ApplicationState.ApplicationActive
                or self._background_hover) and self.edge():
            self.timer.start()
        else:
            self.timer.stop()

    def release_moved_anchor(self, *, allow_client_position=False):
        if not self.revealed_anchor:
            return
        position = self.panel.pos()
        if (position - self._reveal_position).manhattanLength() <= 2:
            return
        if allow_client_position and self._at_reveal_client_position(position):
            return
        self.revealed_anchor = None
        self._hover_origin = None
        self._outside_since = None
        self.arm()

    def _finish_reveal_placement(self):
        restore = self._restore_x11_reveal
        self._restore_x11_reveal = False
        if (restore and self.revealed_anchor and self.panel.isVisible()
                and not self.mouse_buttons_down() and not self.panel._client_drag_active()
                and (self.panel.pos() - self._reveal_position).manhattanLength() > 2
                and not self._at_reveal_client_position(self.panel.pos())):
            # Some X11 window managers place the client at the requested
            # frame coordinates while mapping it. Move the decorated window
            # once it is visible, after the window manager has placed it.
            anchor = self.revealed_anchor
            self.panel.move(self._reveal_position)
            self.revealed_anchor = anchor
            self.arm()
            return
        self.release_moved_anchor(allow_client_position=True)

    def _at_reveal_client_position(self, position):
        return (self._reveal_client_position is not None
                and (position - self._reveal_client_position).manhattanLength() <= 2)

    def check_pointer(self):
        panel = self.panel
        if panel.search_active and (panel.search_input.hasFocus() or panel._pending_search is not None):
            self._outside_since = None
            return
        # X11 can report button-up and the old frame while the WM is still
        # dragging. Stowing here would unmap the window under the pointer.
        if panel._client_drag_active() or (panel._x11_focus and panel._x11_focus.grabbed):
            self._outside_since = None
            return
        edge = self.edge()
        if not edge:
            self.timer.stop()
            return
        screen = panel.screen()
        frame, pos = panel.frameGeometry(), _navigator_cursor_pos(screen)
        # Inactive tools can miss both mouse moves and the viewport leave.
        # Reuse the exit poll for visual feedback without selecting a window.
        if ((self._background_hover or panel._polled_hover) and not panel.window_list.is_dragging()
                and not QApplication.activePopupWidget() and not QApplication.activeModalWidget()
                and not self.mouse_buttons_down() and panel._keyboard_pointer != pos):
            viewport = panel.window_list.viewport()
            local = viewport.mapFromGlobal(pos)
            if viewport.visibleRegion().contains(local):
                panel._keyboard_pointer = None
                panel._set_hovered_item(panel.window_list.itemAt(local), polled=True)
            else:
                panel._set_hovered_item(None)
        # Keep the original hover point through native show/move events, even
        # if the window manager is still adjusting the panel frame.
        hover_open = self._hover_origin is not None
        at_origin = edge == 'top' and hover_open and (pos - self._hover_origin).manhattanLength() <= 3
        # After an overshoot, keep the panel open while the pointer travels
        # back from the system edge into its title bar.
        area = _navigator_work_area(screen)
        if screen.geometry().contains(pos):
            if edge == 'top':
                pos.setY(max(pos.y(), area.top()))
            frame = frame.intersected(area)
        # The Dock can grow over the former handle while the panel is open.
        margin = _RESIZE_MARGIN + (8 if hover_open else 0)
        resize_area = frame.adjusted(-margin, -margin, margin, margin)
        if (at_origin or resize_area.contains(pos)
                or (self.revealed_anchor and area.contains(pos) and self.in_hover_target(pos, edge))):
            self._outside_since = None
            self.wait_for_visit = False
            return
        if (self.wait_for_visit or self._drag_sizes is not None or self.mouse_buttons_down()
                or QApplication.activePopupWidget() or QApplication.activeModalWidget()
                or panel.window_list.is_dragging()):
            self._outside_since = None
            return
        # On a busy Cocoa event loop, a leave or timer can precede the
        # queued list click. Hiding now removes the native click monitor
        # and can send the click through to the terminal underneath.
        if hover_open or self._cocoa_list_visit:
            now = time.monotonic()
            if self._outside_since is None:
                self._outside_since = now
            if now - self._outside_since < self.HOVER_EXIT_DELAY:
                return
        self.stow(screen, edge, panel.frameGeometry())

    @staticmethod
    def _display_fingerprint(screen):
        # Avoid writing raw hardware identifiers to settings. Some virtual
        # displays provide neither an EDID nor a serial number.
        if screen is None or sip.isdeleted(screen):
            return None
        parts = [getattr(screen, field, lambda: '')() for field in
                 ('manufacturer', 'model', 'serialNumber', 'name')]
        if not any(parts):
            return None
        return hashlib.sha256(repr(parts).encode()).hexdigest()[:20]

    def _display_id(self, screen):
        if screen is None:
            return None
        if screen in self._display_keys:
            return self._display_keys[screen]
        base = self._display_fingerprint(screen)
        if not base:
            return None
        # Identical monitors may report the same name and no serial. Allocate
        # slots in desktop order once, retaining surviving screens' slots when
        # displays are unplugged or the desktop origin moves.
        peers = [s for s in QApplication.screens() if self._display_fingerprint(s) == base]
        if screen not in peers:
            return base
        occupied = set(self._display_keys.values())
        for peer in sorted(peers, key=lambda s: (s.geometry().x(), s.geometry().y())):
            if peer in self._display_keys:
                continue
            key = base
            slot = 1
            while key in occupied:
                slot += 1
                key = f'{base}-{slot}'
            self._display_keys[peer] = key
            occupied.add(key)
        return self._display_keys[screen]

    def display_config(self):
        return {'navigator_display_positions': dict(self._screen_positions),
                'navigator_stowed_display': (self._return_display or self._display_id(self.docked_screen))
                if self.docked_screen is not None else None}

    def _remember_position(self):
        key = self._display_id(self.docked_screen)
        if key:
            offset = self.side_handle[1] if self.side_handle else None
            self._screen_positions[key] = [self.docked_edge, self._stow_fraction, offset,
                                           self._manual_fraction is not None]

    def _restore_position(self, screen):
        value = self._screen_positions.get(self._display_id(screen))
        if value is None and self._return_display:
            # A temporary screen may have no saved position of its own.
            value = self._screen_positions.get(self._return_display)
        if not isinstance(value, list) or len(value) != 4:
            return False
        edge, fraction, offset, manual = value
        if (edge not in ('top', 'bottom', 'left', 'right')
                or type(fraction) not in (int, float) or not 0 <= fraction <= 1):
            return False
        self.last_docked_edge = self.docked_edge = edge
        self.side_handle = (edge, offset) if type(offset) is int and 0 <= offset < 100000 else None
        self._manual_fraction = fraction if manual is True else None
        self._stow_bounds = QRect()
        self._stow_fraction = fraction
        return True

    def stow(self, screen, edge, frame, *, dropped=False, restore=False, fraction=None):
        if dropped or fraction is not None:
            self._return_display = None
        if dropped or self.revealed_anchor != (screen, edge) or fraction is not None:
            self._manual_fraction = fraction
        self._placement_timer.stop()
        self._restore_x11_reveal = False
        self._hover_origin = None
        self._outside_since = None
        self._background_hover = False
        self._blocked_hover_rect = None
        self._stow_pointer = _navigator_cursor_pos(screen)
        self.last_docked_edge = edge
        if self.side_handle and self.side_handle[0] != edge:
            self.side_handle = None
        self._screen_settle.stop()
        self._companion = None
        self._set_docked_screen(screen)
        self._remember_companion(self.panel._viewed_window())
        self.docked_edge = edge
        self.timer.stop()
        # Align the expanded panel only after it is off screen. Otherwise
        # an overshooting drop shows a second, snapped frame before the tab.
        QWidget.setVisible(self.panel, False)
        self._last_health = time.time()
        if restore and self._restore_position(screen):
            self.place_on_edge(screen.availableGeometry())
        else:
            self.place_on_edge(screen.availableGeometry(), frame, drop_position=self._stow_pointer if dropped else None)
            self._remember_position()
        # Only suppress a stationary pointer if stowing put it inside the
        # target. From outside, even a one-point move into the target is a visit.
        if not self.in_hover_target(self._stow_pointer, edge):
            self._stow_pointer = None
        self._handle_retries = 0
        self._rebuilt_handle = False
        if QApplication.applicationState() != Qt.ApplicationState.ApplicationActive:
            self.panel._show_on_activate = False
            self.sync_background_visibility()
        else:
            self._show_at_edge(self)
            self._sync_hover_timer()
        self._health_timer.start(2500)
        if self._return_display:
            # The display may have reconnected while the list was expanded.
            self._queue_screen_check()

    def _set_docked_screen(self, screen):
        if self.docked_screen is screen:
            return
        if self.docked_screen is not None and not sip.isdeleted(self.docked_screen):
            self.docked_screen.availableGeometryChanged.disconnect(self.place_on_edge)
            self.docked_screen.geometryChanged.disconnect(self._dock_screen_geometry_changed)
        self.docked_screen = screen
        if screen is not None:
            screen.availableGeometryChanged.connect(self.place_on_edge)
            screen.geometryChanged.connect(self._dock_screen_geometry_changed)

    def _dock_screen_geometry_changed(self):
        self._cancel_handle_drag()
        if self.docked_screen is not None:
            self.place_on_edge(self.docked_screen.availableGeometry())
            self._queue_screen_check()

    def place_on_edge(self, area, frame=None, *, drop_position=None):
        if self.docked_screen is None:
            return
        area = _navigator_work_area(self.docked_screen, area)
        platform = QApplication.platformName()
        x11_side = self.docked_edge in ('left', 'right') and platform == 'xcb'
        same_anchor = x11_side and self.revealed_anchor == (self.docked_screen, self.docked_edge)
        updating_work_area = frame is None
        if frame is None:
            frame = self.panel.frameGeometry()
        missing_frame = (x11_side and (same_anchor or updating_work_area)
                         and self._at_reveal_client_position(frame.topLeft())
                         and frame.topLeft() != self._reveal_position)
        if missing_frame:
            frame = QRect(self._reveal_position, self._reveal_frame_size)
        horizontal = self.docked_edge in ('top', 'bottom')
        if updating_work_area:
            # Hotplug can rebase the same QScreen and move its hidden windows
            # independently. Always start from the original stow, even after
            # a transient work area too small to fit the panel.
            if self.docked_screen.geometry() == self._stow_bounds:
                center = self._stow_center
            else:
                start = area.left() if horizontal else area.top()
                extent = area.width() if horizontal else area.height()
                center = start + round(self._stow_fraction * extent)
        if horizontal:
            if updating_work_area:
                frame.moveLeft(center - frame.width() // 2)
            x, width = self._horizontal_panel_span(frame, area)
            length = min(self.LENGTH, width)
            strip_x = x + (width - length) // 2
            if self.docked_edge == 'bottom':
                y = max(area.top(), area.bottom() - frame.height() + 1)
                strip_y = area.bottom() - self.THICKNESS + 1
            else:
                y = strip_y = area.top()
            strip = QRect(strip_x, strip_y, length, self.THICKNESS)
        else:
            y = self._reveal_position.y() if same_anchor else frame.y()
            y = max(area.top(), min(y, area.bottom() - frame.height() + 1))
            span = min(frame.height(), area.height())
            length = min(self.LENGTH, span)
            offset = 0
            if platform not in ('xcb', 'windows'):
                if drop_position is not None:
                    self.side_handle = (self.docked_edge, max(0, min(drop_position.y() - y, span - 1)))
                # Without a recorded drop, align with the title row on first stow.
                if self.side_handle:
                    offset = max(0, min(self.side_handle[1] - length // 2, span - length))
            if updating_work_area:
                y = max(area.top(), min(center - offset - length // 2, area.bottom() - span + 1))
            if self.docked_edge == 'right':
                x = max(area.left(), area.right() - frame.width() + 1)
                strip_x = area.right() - self.THICKNESS + 1
            else:
                x = strip_x = area.left()
            strip = QRect(strip_x, y + offset, self.THICKNESS, length)
        # Direct dragging can put the handle closer to a corner than the
        # centre of the fully visible expanded panel.
        if self._manual_fraction is not None:
            if horizontal:
                start = area.left() + round(area.width() * self._manual_fraction) - length // 2
                strip.moveLeft(max(area.left(), min(start, area.right() - length + 1)))
            else:
                start = area.top() + round(area.height() * self._manual_fraction) - length // 2
                strip.moveTop(max(area.top(), min(start, area.bottom() - length + 1)))
        position = QPoint(x, y)
        if missing_frame:
            # While these coordinates describe the client, preserve the frame inset.
            inset = self._reveal_client_position - self._reveal_position
            if position != self._reveal_position:
                self.panel.move(position + inset)
            self._reveal_client_position = position + inset
        else:
            self.panel.move(position)
            self._reveal_client_position = self.panel.geometry().topLeft() if x11_side else None
        self._reveal_frame_size = frame.size()
        self._reveal_position = position
        if not updating_work_area:
            self._stow_bounds = QRect(self.docked_screen.geometry())
            self._stow_center = (strip.x() if horizontal else strip.y()) + length // 2
            start = area.left() if horizontal else area.top()
            extent = area.width() if horizontal else area.height()
            self._stow_fraction = (self._stow_center - start) / max(1, extent)
        self._expected_strip = QRect(strip)
        self.setGeometry(strip)
        if QApplication.platformName() == 'cocoa':
            self._queue_inline_check()
        # Creating the NSPanel before its first placement queues a 640x480
        # resize that can overwrite the handle geometry during cold startup.
        if not self._native_handle_ready and QApplication.platformName() == 'cocoa':
            _configure_passive_panel(self, hide_on_deactivate=False, edge_handle=True)
            if self.windowHandle() is not None:
                self.windowHandle().installEventFilter(self)
                self._native_handle_ready = True

    def dismiss(self):
        self._inline_check.stop()
        self._clear_inline()
        self._cancel_handle_drag()
        self._highlight.stop()
        self._clear_failure()
        self._health_timer.stop()
        self._edge_wake.stop()
        self._stop_input_recovery()
        self._focus_recovery_pending = False
        self._visibility_check.stop()
        self._screen_settle.stop()
        self._companion = None
        self._placement_timer.stop()
        self._focus_settle.stop()
        self._restore_x11_reveal = False
        self._reveal_on_activate = False
        self._background_hover = False
        self._stop_background_checks()
        self.revealed_anchor = None
        self._stow_pointer = None
        self.hover_timer.stop()
        if self.docked_screen is not None:
            self._set_docked_screen(None)
            self.docked_edge = None
            self.hide()

    @staticmethod
    def _terminal_visible_behind_panel(windows, terminal_ids, screen, panel, *, require_front=False):
        # WindowServer returns front-to-back desktop coordinates. Exclude regions
        # already covered before deciding which application the panel would cover.
        uncovered = QRegion(screen).united(QRegion(panel))
        terminal_visible = False
        for window in windows:
            if window.get('kCGWindowLayer') != 0 or window.get('kCGWindowAlpha', 1) <= 0:
                continue
            bounds = window['kCGWindowBounds']
            rect = QRectF(bounds['X'], bounds['Y'], bounds['Width'], bounds['Height']).toAlignedRect()
            visible = uncovered.intersected(rect)
            if visible.isEmpty():
                continue
            if window.get('kCGWindowNumber') in terminal_ids:
                terminal_visible |= visible.intersects(screen)
            elif window.get('kCGWindowOwnerPID') != os.getpid():
                if visible.intersects(panel) or (require_front and not terminal_visible and visible.intersects(screen)):
                    return False
            uncovered -= QRegion(rect)
            if uncovered.isEmpty():
                break
        return terminal_visible

    def _can_show_in_background(self, *, check_panel=False):
        from AppKit import NSApplication
        from Quartz import (CGWindowListCopyWindowInfo, kCGNullWindowID,
                            kCGWindowListExcludeDesktopElements, kCGWindowListOptionOnScreenOnly)

        if NSApplication.sharedApplication().isHidden():
            return False
        windows = CGWindowListCopyWindowInfo(
            kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID)
        docked = self.docked_screen is not None
        # A click elsewhere can leave the terminal covered on this display.
        if docked and not self._foreground_on_other_screen(windows or ()):
            return False

        import objc
        terminal_ids = {
            objc.objc_object(c_void_p=int(w.winId())).window().windowNumber()
            for w in QApplication.topLevelWidgets()
            if isinstance(w, main_window.MainWindow) and w.isVisible() and not w.isMinimized()
        }
        # A hover can race a window-order change. Check the docked screen
        # again immediately before expanding, using the full panel footprint.
        screen = self.docked_screen if docked else self.panel.screen()
        footprint = self.panel.frameGeometry() if check_panel or not docked else self.geometry()
        return self._terminal_visible_behind_panel(
            windows or (), terminal_ids, screen.geometry(), footprint, require_front=docked)

    def _foreground_on_other_screen(self, windows):
        from AppKit import NSWorkspace
        foreground = NSWorkspace.sharedWorkspace().frontmostApplication()
        if foreground is None or foreground.processIdentifier() == os.getpid():
            return False
        pid = foreground.processIdentifier()
        # WindowServer orders these front to back. Bounds and Qt screen geometry
        # both use desktop points, with the origin at the primary screen's top left.
        for window in windows:
            if window.get('kCGWindowOwnerPID') != pid or window.get('kCGWindowLayer') != 0:
                continue
            bounds = window['kCGWindowBounds']
            frame = QRectF(bounds['X'], bounds['Y'], bounds['Width'], bounds['Height'])
            if frame.isEmpty() or window.get('kCGWindowAlpha', 1) <= 0:
                continue
            screen = QApplication.screenAt(frame.center().toPoint())
            if screen is not None:
                return screen != self.docked_screen and not frame.intersects(QRectF(self.geometry()))
        return False

    def _queue_background_order_check(self, event=None):
        if self._background_timer.isActive():
            self._background_settle.start(0)

    def _recheck_background_order(self):
        interval = self._background_settle.interval()
        self.sync_background_visibility()
        # AppKit can deliver a press or deactivate before WindowServer finishes
        # reordering. Recheck briefly, then return to the idle fallback.
        if self._background_timer.isActive() and interval < 280:
            self._background_settle.start(max(35, interval * 2))

    def _start_background_checks(self):
        self._background_timer.start()
        self._queue_background_order_check()
        if self._native_mouse_buttons is not None:
            from AppKit import NSEvent, NSEventMaskLeftMouseDown, NSEventMaskRightMouseDown
            self._click_monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                NSEventMaskLeftMouseDown | NSEventMaskRightMouseDown, self._queue_background_order_check)

    def _block_background_hover(self):
        # Poll throttling ends on a window-order refresh. The visit itself
        # survives that refresh and any focus settling until the user leaves.
        self._background_hover_blocked = True
        self._blocked_hover_rect = self.geometry()

    def _restore_hover_guard(self):
        pos = _navigator_cursor_pos(self.docked_screen)
        visit = self._blocked_hover_rect
        if visit is not None and self.isVisible() and visit == self.geometry() and visit.contains(pos):
            self._stow_pointer = None
        else:
            self._blocked_hover_rect = None
            self._stow_pointer = pos

    def _stop_background_checks(self):
        self._background_hover_blocked = False
        self._background_timer.stop()
        self._background_settle.stop()
        self._background_reveal.stop()
        if self._click_monitor is not None:
            from AppKit import NSEvent
            NSEvent.removeMonitor_(self._click_monitor)
            self._click_monitor = None

    def sync_background_visibility(self, state=None, *, confirm_reveal=False):
        # Screen changes can arrive after the activation handler has stopped
        # the background timers. Let the settle callback read the final state.
        if self._focus_settle.isActive():
            return
        if state is None:
            state = QApplication.applicationState()
        surface = self if self.docked_screen is not None else self.panel
        if (QApplication.platformName() != 'cocoa' or state != Qt.ApplicationState.ApplicationInactive
                or len(QApplication.screens()) < 2
                or (surface is self.panel and not self.panel._show_on_activate)):
            self._stop_background_checks()
            visible = False
        else:
            if not self._background_timer.isActive():
                self._start_background_checks()
            try:
                visible = self._can_show_in_background()
            except (ImportError, AttributeError, RuntimeError):
                visible = False
        if state == Qt.ApplicationState.ApplicationActive:
            return
        if surface is self:
            # Retry a covered visit only after a window-order refresh. The
            # next pointer poll rechecks position, buttons and popup state.
            self._background_hover_blocked = False
            if visible:
                if not self.hover_timer.isActive():
                    self._restore_hover_guard()
                    self.hover_timer.start(100)
            else:
                self.hover_timer.stop()
        elif self._background_timer.isActive() and self.revealed_anchor and self._hover_origin is not None:
            # A foreground hover can remain visible on another display
            # after deactivation. Keep tracking its exit just like a visit
            # that began in the background.
            self._background_hover = True
        if surface is self.panel and self.revealed_anchor and self._background_hover:
            # A deliberate visit can open immediately. If another window
            # covers the destination, restore the handle instead of leaving
            # an invisible expanded panel waiting for activation.
            if not visible:
                screen, edge = self.revealed_anchor
                still_hovering = self.geometry().contains(_navigator_cursor_pos(screen))
                self.stow(screen, edge, self.panel.frameGeometry())
                # Coverage interrupted an existing visit, unlike a manual
                # drop that places a handle under a stationary pointer.
                if still_hovering and self.isVisible():
                    self._stow_pointer = None
                    self._block_background_hover()
                return
            if not self.timer.isActive():
                self.arm()
            confirm_reveal = True
        if surface is self.panel and visible and not surface.isVisible() and not confirm_reveal:
            # Dock and Stage Manager transitions can briefly expose the terminal
            # between two covered frames. Recheck before ordering its panel in.
            if not self._background_reveal.isActive():
                self._background_reveal.start()
            return
        self._background_reveal.stop()
        if visible != surface.isVisible():
            QWidget.setVisible(surface, visible)

    def _show_at_edge(self, widget):
        if self._focus_settle.isActive() or QApplication.applicationState() != Qt.ApplicationState.ApplicationActive:
            return
        if QApplication.platformName() == 'cocoa':
            try:
                import objc
                from AppKit import NSWindowAnimationBehaviorNone
                native = objc.objc_object(c_void_p=int(widget.winId())).window()
                native.setAnimationBehavior_(NSWindowAnimationBehaviorNone)
            except (ImportError, AttributeError, RuntimeError):
                logger.debug("Navigator collection behavior unavailable", exc_info=True)
        widget.show()
        # show() can synchronously deliver hide or deactivation events.
        if (QApplication.applicationState() == Qt.ApplicationState.ApplicationActive
                and not sip.isdeleted(self) and not self._focus_settle.isActive()
                and not sip.isdeleted(widget) and widget.isVisible()):
            widget.raise_()

    def reveal(self):
        if (self.docked_screen is not None and self._background_timer.isActive()
                and self._hover_origin is not None and self.isVisible()
                and QApplication.applicationState() == Qt.ApplicationState.ApplicationInactive):
            # show() dismisses the handle synchronously. Check the already
            # positioned panel first so a covered destination leaves it intact.
            try:
                available = self._can_show_in_background(check_panel=True)
            except (ImportError, AttributeError, RuntimeError):
                available = False
            if not available:
                self._block_background_hover()
                self._hover_origin = None
                return
            self.panel.show()
            if self.panel.isVisible():
                self._align_revealed_panel()
            return
        if self.docked_screen is not None and QApplication.applicationState() == Qt.ApplicationState.ApplicationActive:
            position = self._reveal_position
            if self._reveal_client_position is not None and self.panel.frameGeometry() == self.panel.geometry():
                # X11 may unparent the hidden window before the next reveal.
                # Position the client so restoring its frame keeps the intended top edge.
                position = self._reveal_client_position
            if self.panel.pos() != position and not self._at_reveal_client_position(self.panel.pos()):
                self.panel.move(position)
            self._show_at_edge(self.panel)
            if self._reveal_client_position is not None and self.revealed_anchor:
                self._restore_x11_reveal = True
                self._placement_timer.start(120)
            self._align_revealed_panel()

    def _align_revealed_panel(self):
        # Stage Manager can inset a newly ordered-in window from the left edge.
        position = self._reveal_position
        if self.panel.pos() != position and not self._at_reveal_client_position(self.panel.pos()):
            anchor, origin = self.revealed_anchor, self._hover_origin
            self.panel.move(position)
            self.revealed_anchor, self._hover_origin = anchor, origin
            self.arm()

    def _marker_center(self):
        # All states share the former output position. Avoid the central icon.
        center = QRectF(self.rect()).center()
        if self.docked_edge in ('top', 'bottom'):
            return center + QPointF(-20, 0)
        return center + QPointF(0, 20)

    def _update_marker(self):
        center = self._marker_center()
        self.update(QRectF(center - QPointF(5, 5), center + QPointF(5, 5)).toAlignedRect())

    def _update_task_hint(self, counts):
        listing = self.panel.window_list
        rows, lines = [], []
        for kind, color in (('alert', NAV_COLORS[NAV_PRIORITY['alert']]), ('waiting', listing.waiting_color),
                            ('done', NAV_COLORS[NAV_PRIORITY['done']]), ('output', listing.output_color.name())):
            if not counts[kind]:
                continue
            label = t(f'window.task_{kind}')
            lines.append(f'{label}  {counts[kind]}')
            rows.append(f'<tr><td style="color:{color}">●</td><td>{escape(label)}</td>'
                        f'<td align="right"><b>{counts[kind]}</b></td></tr>')
        hint = '<table cellspacing="3">' + ''.join(rows) + '</table>' if rows else self.accessibleName()
        if any(counts[kind] for kind in NAV_PRIORITY):
            action = t('window.next_task')
            hint += f'<div>{escape(action)}</div>'
            lines.extend(('', action))
        if self.toolTip() != hint:
            # Qt caches an open tooltip. Refresh only our own while still hovered.
            refresh = QToolTip.isVisible() and QToolTip.text() == self.toolTip()
            self.setToolTip(hint)
            self.setAccessibleDescription('\n'.join(lines))
            if refresh:
                cursor = QCursor.pos()
                if self.rect().contains(self.mapFromGlobal(cursor)):
                    QToolTip.showText(cursor, hint, self)

    def _marker_color(self):
        if self._fade.state() == self._fade.State.Running:
            return self._fade.currentValue()
        return _status_color(self.panel.window_list, self._has_attention, self._output_seed)

    def _transition_marker(self, attention, seed):
        # If another notification arrives mid-transition, continue from the visible color.
        start = self._marker_color()
        self._fade.stop()
        self._has_attention, self._output_seed = attention, seed
        # Match the pulse phase at handoff to the normal output timer.
        end = _status_color(self.panel.window_list, attention, seed, ahead=self._fade.duration() / 1000)
        if not start.alpha():
            start = QColor(end)
            start.setAlpha(0)
        if not end.alpha():
            end = QColor(start)
            end.setAlpha(0)
        if start != end:
            self._fade.setStartValue(start)
            self._fade.setEndValue(end)
            self._fade.start()
        self._update_marker()

    def sync_markers(self):
        if not self.isVisible():
            return
        listing = self.panel.window_list
        counts = dict(output=0, waiting=0, done=0, alert=0)
        attention = 0
        seed = None
        for item, window in self.panel._listed_windows():
            attention = max(attention, item.data(NAV_ATTENTION_ROLE) or 0)
            for kind in window._nav_attention_terms.values():
                counts[kind] += 1
            if window._nav_nonterminal_attention:
                counts["done"] += 1
            if window.has_nav_output:
                # An alerted pane counts once. Keep counting other active panes for the tooltip.
                running = sum(term not in window._nav_attention_terms for term in window._nav_output_terms)
                counts["output"] += running
                if running and seed is None and id(window) != listing.viewed_window_id:
                    seed = item.data(_NAV_PULSE_ROLE)
        self._update_task_hint(counts)
        # Recompute from live output when the last notification is acknowledged.
        if attention:
            seed = None
        if attention != self._has_attention or (seed is None) != (self._output_seed is None):
            self._transition_marker(attention, seed)
        else:
            self._output_seed = seed
        if seed is None:
            self._pulse_timer.stop()
        elif not self._pulse_timer.isActive():
            self._pulse_timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        self.sync_markers()
        self._fade.stop()  # Show the current state immediately when stowing.

    def hideEvent(self, event):
        self._blocked_hover_rect = None
        if QApplication.platformName() == 'cocoa':
            self._queue_inline_check()
        self._cancel_handle_drag()
        self._pulse_timer.stop()
        self._fade.stop()
        self._click_animation.stop()
        self._click_animation.setCurrentTime(0)
        super().hideEvent(event)

    def paintEvent(self, event):
        self._paint_handle(QPainter(self), self.rect(), self.docked_edge)

    def _paint_handle(self, painter, rect, edge, *, preview=False):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        theme = self.panel._theme
        surface = QColor(theme['bg_medium'])
        # Extend the attached corners past the screen edge, rounding only the exposed end.
        body = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = 9
        body.adjust(-radius if edge == 'left' else 0, -radius if edge == 'top' else 0,
                    radius if edge == 'right' else 0, radius if edge == 'bottom' else 0)
        painter.setBrush(surface)
        highlight = preview or self._handle_dragging or self._highlight.isActive()
        painter.setPen(QPen(QColor(theme['accent' if highlight else 'border']), 4 if highlight else 1))
        painter.drawRoundedRect(body, radius, radius)
        if highlight or self.underMouse():
            tint = QColor(theme['accent'])
            tint.setAlpha(52 if highlight else 28)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(tint)
            painter.drawRoundedRect(body, radius, radius)

        color = self._marker_color()
        if color.alpha():
            center = QRectF(rect).center() + (QPointF(-20, 0) if edge in ('top', 'bottom') else QPointF(0, 20))
            _draw_dot(painter, center, color, self._click_animation.currentValue())

        painter.translate(rect.width() / 2, rect.height() / 2)
        painter.save()
        painter.rotate({'right': 0, 'bottom': 90, 'left': 180, 'top': 270}.get(edge, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme['accent']))
        painter.drawRoundedRect(QRectF(self.THICKNESS / 2 - 4, -8, 2.5, 16), 1.25, 1.25)
        painter.restore()

        # The overlapping windows stay upright on all four edges.
        painter.setPen(QPen(QColor(theme['text_dim']), 1.4))
        painter.drawRoundedRect(QRectF(-7, -6, 11, 8), 1.7, 1.7)
        painter.setPen(QPen(QColor(theme['text']), 1.4))
        painter.drawRoundedRect(QRectF(-4, -2, 11, 8), 1.7, 1.7)

    def _remember_companion(self, window):
        # Only follow a terminal that shared the handle's display before hotplug.
        if (self.docked_screen is not None and window is not None
                and window.screen() is self.docked_screen and not self._screen_settle.isActive()):
            self._companion = weakref.ref(window)

    def _companion_screen(self, screens):
        window = self._companion() if self._companion else None
        if window is not None and not sip.isdeleted(window) and not window._closing_in_progress:
            screen = window.screen()
            if screen in screens:
                return screen
        return None

    def _queue_screen_check(self):
        if self.docked_screen is not None:
            # The OS can migrate application windows after sending the display event.
            self._screen_settle.start(250)

    def _move_stowed_handle(self, screen):
        self._set_docked_screen(screen)
        self.revealed_anchor = None
        self._stow_pointer = _navigator_cursor_pos(self.docked_screen)
        self._restore_position(screen)
        self.place_on_edge(screen.availableGeometry())

    def _settle_screen(self):
        screens = QApplication.screens()
        if self.docked_screen is None or not screens:
            return
        target = None
        if self._return_display:
            target = next((s for s in screens if self._display_id(s) == self._return_display), None)
            if target is not None:
                self._return_display = None
                self._companion = None
        if target is None:
            target = self._companion_screen(screens)
        if target is None:
            target = self.docked_screen if self.docked_screen in screens else screens[0]
        if target is not self.docked_screen:
            self._move_stowed_handle(target)
        else:
            # The compositor may have moved the tool independently of its panel.
            self.place_on_edge(target.availableGeometry())
        self.sync_background_visibility()
        self._health_timer.start(1800)
        if self._screen_settle.interval() == 250:
            self._screen_settle.start(1250)

    def _screen_added(self, screen):
        self._cancel_handle_drag()
        self._queue_screen_check()
        self.sync_background_visibility()

    def screen_removed(self, screen):
        self._cancel_handle_drag()
        if self._drag_dock and self._drag_dock[0] is screen:
            self._set_drop_target(None)
        removed_key = self._display_keys.pop(screen, None)
        if screen is self.docked_screen:
            if not self._return_display:
                self._return_display = removed_key or self._display_fingerprint(screen)
            remaining = [s for s in QApplication.screens() if s is not screen]
            if remaining:
                self._move_stowed_handle(self._companion_screen(remaining) or remaining[0])
            else:
                self.dismiss()
                self.panel.show()
        self._queue_screen_check()
        if self.revealed_anchor and self.revealed_anchor[0] is screen:
            self.revealed_anchor = None
            self.arm()

    def enterEvent(self, event):
        super().enterEvent(event)
        self.update()
        # A queued enter can arrive after the pointer has already left the edge.
        self._poll_edge()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.update()

    @staticmethod
    def _closest_edge(area, pos, previous=None):
        distances = {'left': abs(pos.x() - area.left()), 'right': abs(pos.x() - area.right()),
                     'top': abs(pos.y() - area.top()), 'bottom': abs(pos.y() - area.bottom())}
        nearest = min(distances, key=distances.get)
        if previous and distances[previous] <= distances[nearest] + 14:
            return previous
        return nearest

    def _drag_target(self, pos):
        # Qt global coordinates are logical pixels, including on mixed-DPI
        # desktops. Keep the same relative point along the long axis.
        screen = QApplication.screenAt(pos)
        if screen is None:
            return None
        area = _navigator_work_area(screen)
        previous = self._handle_preview.edge if self._drag_screen is screen else None
        edge = self._closest_edge(area, pos, previous)
        horizontal = edge in ('top', 'bottom')
        length = min(self.LENGTH, area.width() if horizontal else area.height())
        offset = round(self._grab_fraction * (length - 1))
        if horizontal:
            x = max(area.left(), min(pos.x() - offset, area.right() - length + 1))
            y = area.top() if edge == 'top' else area.bottom() - self.THICKNESS + 1
            rect = QRect(x, y, length, self.THICKNESS)
        else:
            y = max(area.top(), min(pos.y() - offset, area.bottom() - length + 1))
            x = area.left() if edge == 'left' else area.right() - self.THICKNESS + 1
            rect = QRect(x, y, self.THICKNESS, length)
        return screen, edge, rect

    def _dock_handle(self, screen, edge, pos):
        area = _navigator_work_area(screen)
        horizontal = edge in ('top', 'bottom')
        fraction = ((pos.x() - area.left()) / max(1, area.width()) if horizontal else
                    (pos.y() - area.top()) / max(1, area.height()))
        frame = self.panel.frameGeometry()
        frame.moveCenter(pos)
        self.panel.hide()
        self.side_handle = None if horizontal else (edge, frame.height() // 2)
        self._native_recovery_times.clear()
        self.stow(screen, edge, frame, fraction=max(0., min(1., fraction)))
        self.panel._save_navigator_config()
        self._highlight.start(650)
        self.update()

    def _dock_from_menu(self, edge):
        if self.docked_screen is not None:
            self._dock_handle(self.docked_screen, edge, _navigator_work_area(self.docked_screen).center())

    def _handle_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet(menu_qss(self.panel._theme))
        for edge in ('left', 'right', 'top', 'bottom'):
            action = menu.addAction(t('window.dock_' + edge))
            action.setCheckable(True)
            action.setChecked(self.docked_edge == edge)
            action.triggered.connect(lambda checked, side=edge: self._dock_from_menu(side))
        menu.addSeparator()
        menu.addAction(t('window.reset_handle'), lambda: self.panel.reset_handle_position(self.docked_screen))
        hide = menu.addAction(t('window.edge_auto_hide'))
        hide.setCheckable(True)
        hide.setChecked(self.auto_hide)
        hide.triggered.connect(self.panel._set_edge_auto_hide)
        menu.aboutToHide.connect(self._suppress_menu_hover)
        menu.aboutToHide.connect(menu.deleteLater)
        return menu

    def _suppress_menu_hover(self):
        self._stow_pointer = _navigator_cursor_pos(self.docked_screen)

    def _cancel_handle_drag(self):
        if self._handle_press is None:
            return
        self._handle_press = None
        self._handle_dragging = False
        self._drag_screen = None
        if not sip.isdeleted(self._handle_preview):
            QApplication.instance().removeEventFilter(self._handle_preview)
            self._handle_preview.hide()
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.update()

    def mouseMoveEvent(self, event):
        if self._handle_press is None or not event.buttons() & Qt.MouseButton.LeftButton:
            return super().mouseMoveEvent(event)
        pos = event.globalPosition().toPoint()
        if not self._handle_dragging and (pos - self._handle_press).manhattanLength() < QApplication.startDragDistance():
            return
        if not self._handle_dragging:
            self._handle_dragging = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.update()
        preview = self._handle_preview
        target = self._drag_target(pos)
        if target is None:
            self._drag_screen = None
            preview.hide()
        else:
            self._drag_screen, preview.edge, rect = target
            preview.setGeometry(rect)
            preview.show()
            preview.update()
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self._handle_press is None:
            return super().mouseReleaseEvent(event)
        dragged = self._handle_dragging
        target = self._drag_target(event.globalPosition().toPoint()) if dragged else None
        self._cancel_handle_drag()
        if target and self.docked_screen is not None:
            screen, edge, rect = target
            center = rect.topLeft() + QPoint(rect.width() // 2, rect.height() // 2)
            self._dock_handle(screen, edge, center)
        elif not dragged and self.rect().contains(event.position().toPoint()):
            self.reveal()
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self._cancel_handle_drag()
            self._handle_menu().popup(event.globalPosition().toPoint())
            event.accept()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        jump = (event.button() == Qt.MouseButton.LeftButton and self._has_attention
                and self._in_marker_slot(event.position()))
        if jump and not QApplication.activeModalWidget() and not QApplication.activePopupWidget():
            if (QApplication.platformName() == 'cocoa'
                    and QApplication.applicationState() == Qt.ApplicationState.ApplicationInactive):
                from AppKit import NSApplication
                NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            self._stow_pointer = _navigator_cursor_pos(self.docked_screen)
            self._click_animation.stop()
            self._click_animation.start()
            self.panel._jump_to_task()
            event.accept()
            return
        if (QApplication.platformName() == 'cocoa' and self.isVisible()
                and QApplication.applicationState() == Qt.ApplicationState.ApplicationInactive):
            from AppKit import NSApplication
            self._reveal_on_activate = True
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        else:
            self._release_missing_since = None
            self._native_drag_press = bool(self._native_mouse_buttons and self._native_mouse_buttons() & 1)
            self._handle_press = event.globalPosition().toPoint()
            horizontal = self.docked_edge in ('top', 'bottom')
            offset = event.position().x() if horizontal else event.position().y()
            self._grab_fraction = offset / max(1, (self.width() if horizontal else self.height()) - 1)
            self._drag_screen = self.docked_screen
            self._handle_preview.edge = self.docked_edge
            QApplication.instance().installEventFilter(self._handle_preview)
        event.accept()


class WindowNavigatorPanel(QWidget):
    """窗口快速导航面板，可内嵌或悬浮在本应用的终端窗口上。"""

    window_list_rebuilt = pyqtSignal()
    window_switch_requested = pyqtSignal(object)  # 请求切换到某个窗口
    panel_closed = pyqtSignal()  # 面板关闭信号

    def __init__(self, parent=None, embedded=False, pin_to=None):
        # embedded=True：作为普通子控件嵌入到窗口左侧栏（无独立窗口标志、无标题栏）；
        # embedded=False：原来的浮动置顶小窗口。
        # pin_to：高亮钉死在指定窗口上（内嵌面板传宿主窗口）——列表高亮永远标识
        # 「本面板属于哪个窗口」，不跟随全局活动窗口；浮动面板不传，保持跟随。
        # Creating the Cocoa window handle can deliver move/resize events immediately.
        self._edge_tab = None
        self._resize_border = None
        self._embedded = embedded
        self._folded_menu = None
        self._toolbar_title = None
        self._toolbar_viewport = None
        self._natural_menu_width = 0
        self._switch_on_hover = True
        import weakref as _weakref_pin
        self._pinned_ref = _weakref_pin.ref(pin_to) if pin_to is not None else None
        backend = QApplication.platformName()
        self._passive_clicks = not embedded and (backend in ('xcb', 'windows') or backend.startswith('wayland'))
        if embedded:
            super().__init__(parent)
        else:
            flags = Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint
            if self._passive_clicks:
                flags |= Qt.WindowType.WindowDoesNotAcceptFocus
            super().__init__(parent, flags)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
            self._toggle_action = None
            self._search_shortcut_actions = ()
            self.setWindowTitle(t("window.navigator_title"))
            self.setMinimumSize(200, 150)
            self.resize(250, 300)

        self._show_on_activate = False
        self._search_dismissed = False
        self._pending_search = None
        self._x11_focus = _X11NavigatorFocus(self) if not embedded and QApplication.platformName() == 'xcb' else None
        self._edge_tab = None if embedded else _NavigatorEdgeTab(self)
        # 排序方式: 'time' (按创建时间) / 'name' (按名称) / 'manual' (手动排序)
        self._sort_mode = 'time'
        # 简洁显示模式：只显示文件夹名
        self._compact_mode = True
        self._folder_aliases = {}
        self._shared_folder_ids = set()
        # 快速关闭：勾选后右键"强制关闭"跳过确认弹窗
        self._quick_close = False
        self._show_maximize_button = False
        # 手动排序的窗口顺序（存储窗口ID）
        self._manual_order = []
        self._persisted_order = []  # 工作区窗口 ID，跨重启稳定

        # QListWidgetItem 的 UserRole 只存 id(window)（Python int），不直接存 QObject 指针。
        # 否则 force-close 时 Qt 在 dispatchEnterLeave 等回调里读取 item.data() 会
        # 触发 sip 把已释放的 C++ 指针转回 Python → EXC_BAD_ACCESS。
        # 这个 dict 把 id 映射回当前活着的 MainWindow（弱引用，避免阻止 GC）。
        import weakref as _weakref
        self._window_refs: "dict[int, _weakref.ReferenceType]" = {}

        self._theme = dict(_FALLBACK_THEME)
        self._setup_ui()
        self._maximize_button_timer = QTimer(self)
        self._maximize_button_timer.setSingleShot(True)
        self._maximize_button_timer.timeout.connect(self._sync_maximize_button)
        self._resize_border = None if embedded else _NavigatorResizeBorder(self)
        if self._resize_border is not None:
            self._resize_border.installEventFilter(self)
            if isinstance(self.title_label, _NavigatorMoveTitle):
                self.title_label.installEventFilter(self)
        viewed = pin_to if pin_to is not None else QApplication.activeWindow()
        if isinstance(viewed, main_window.MainWindow):
            self.window_list.viewed_window_id = id(viewed)
        self._apply_style()
        self._load_navigator_config()

        # 新建面板时继承当前已存在面板的排序模式与手动顺序，
        # 使多窗口列表保持一致（_manual_order 存 id(window)，跨窗口可直接复用）。
        try:
            for nav in main_window.MainWindow._iter_navigators():
                if nav is self:
                    continue
                self._sort_mode = nav._sort_mode
                self._manual_order = list(nav._manual_order)
                self._persisted_order = list(nav._persisted_order)
                self.window_list.show_drag_hint(self._sort_mode == 'manual')
                break
        except Exception:
            logger.debug("__init__: suppressed exception", exc_info=True)

        # 缓存上次的窗口信息，避免不必要的刷新
        self._last_window_info = []
        self._cached_windows = []  # 缓存窗口引用
        self._items_by_window = {}

        # 刷新以事件驱动为主：建/关窗、换色、换目录、切 tab 走
        # _broadcast_navigator_refresh 主动推；标题变化/异常销毁由每个窗口的
        # windowTitleChanged/destroyed 信号即时触发（_refresh_window_list 里挂钩）。
        # 轮询只留低频兜底，接住不经上述任何路径的漏网变化（如窗口被隐藏）。
        self._hooked_windows = weakref.WeakSet()
        self._refresh_timer = QTimer(self)
        self._refresh_timer.timeout.connect(self._check_and_refresh)
        self._refresh_timer.start(30000)
        if not embedded and QApplication.platformName() == 'cocoa':
            # winId() creates the NSPanel. Give it the restored size from
            # the outset: its queued initial resize can arrive before show().
            position = self.pos() if self.testAttribute(Qt.WidgetAttribute.WA_Moved) else None
            _configure_passive_panel(self, hide_on_deactivate=False)
            if self.windowHandle() is not None:
                self.windowHandle().installEventFilter(self._edge_tab)
            if position is not None:
                # Native frame margins are now known; move by the frame origin.
                self.move(position)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # 标题
        # 标题行右侧：整组搬家把手——抓住它一次拖动列表里的全部窗口（换显示器用）
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        if self._embedded:
            self._header_row = title_row
            self._fold_shortcut_hint = ""
            title_row.setSpacing(4)
            self.fold_button = QToolButton()
            self.fold_button.setObjectName("navigatorDisclosure")
            self.fold_button.setCheckable(True)
            self.fold_button.setMinimumWidth(1)
            title_row.addWidget(self.fold_button)
            title_row.addStretch()
            self.window_menu_button = _WindowSwitchButton(self)
            self.window_menu_button.setObjectName("navigatorSwitcher")
            self.window_menu_button.setMinimumWidth(1)
            self.window_menu_button.clicked.connect(self._show_folded_windows)
            title_row.addWidget(self.window_menu_button)
            self._header_buttons = (self.fold_button, self.window_menu_button)
            for button in self._header_buttons:
                button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                button.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            platform = QApplication.platformName()
            movable = platform == 'xcb' or platform.startswith('wayland')
            title_type = _NavigatorMoveTitle if movable else QLabel
            self.title_label = title_type(t("window.navigator_list_title"))
            self.title_label.setMinimumWidth(1)
            title_row.addWidget(self.title_label, 1 if movable else 0)
            if not movable:
                title_row.addStretch()
        self.maximize_all_btn = QPushButton()
        self.maximize_all_btn.setFixedSize(28, 24)
        self.maximize_all_btn.setIconSize(QSize(16, 16))
        self.maximize_all_btn.setAccessibleName(t("window.maximize_all"))
        self.maximize_all_btn.setToolTip(t("window.maximize_all"))
        self.maximize_all_btn.clicked.connect(self._maximize_all_windows)
        self.maximize_all_btn.hide()
        title_row.addWidget(self.maximize_all_btn)

        self.group_move_grip = GroupMoveGrip(self._group_move_windows)
        self.group_move_grip.setToolTip(t("window.group_move_tooltip"))
        self.group_move_grip.moved.connect(self._force_refresh)
        title_row.addWidget(self.group_move_grip)
        layout.addLayout(title_row)

        if self._embedded:
            self.navigator_body = QWidget()
            layout.addWidget(self.navigator_body)
            layout = QVBoxLayout(self.navigator_body)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(6)

        # 搜索框
        self._search_composing = False
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(t("window.search_placeholder"))
        self.search_input.setClearButtonEnabled(True)
        self.search_input.installEventFilter(self)
        self.search_input.textEdited.connect(self._begin_keyboard_navigation)
        self.search_input.textChanged.connect(self._filter_window_list)
        layout.addWidget(self.search_input)

        # 窗口列表
        self.window_list = NavListWidget()
        self.window_list.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.window_list.setHorizontalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self._no_matches = QLabel(t("window.no_matches"))
        self._no_matches.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._no_matches.setWordWrap(True)
        self._no_matches.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        QVBoxLayout(self.window_list.viewport()).addWidget(self._no_matches)
        self._no_matches.hide()
        # 拖出列表、在另一块显示器上松手 → 把该窗口搬过去
        self.window_list.dropped_outside.connect(self._on_item_dropped_outside)
        self.window_list.thumbnail_provider = self._window_thumbnail
        self.window_list.merge_target = self._merge_target
        # 使用自定义 delegate 禁用默认选中高亮
        self.window_list.setItemDelegate(NoHighlightDelegate(self.window_list))
        # 启用拖拽排序
        self.window_list.setDragEnabled(True)
        self.window_list.setAcceptDrops(True)
        self.window_list.setDropIndicatorShown(True)
        self.window_list.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.window_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        # 列表样式由 _apply_list_font_size() 按当前主题 + 字号统一设置
        # （不设置悬停样式，由代码动态控制）
        # 内嵌模式下让列表保持紧凑（顶部一小条），把纵向空间留给下方的文件面板；
        # 窗口很多时列表内部滚动。高度可由底部手柄拖拽调整（见 set_embedded_list_height）。
        self.EMBED_LIST_MIN_H = 60
        self._embedded_list_height = 180
        if self._embedded:
            self.window_list.setMinimumHeight(self.EMBED_LIST_MIN_H)
            self.set_embedded_list_height(self._embedded_list_height)
        # 启用鼠标追踪以支持悬停效果
        self.window_list.setMouseTracking(True)
        self.window_list.itemEntered.connect(self._on_item_entered)
        self._keyboard_pointer = None
        self._search_layout = None
        self._hovered_item = None
        self._polled_hover = False
        self._hover_visible_rect = QRect()
        self._hover_layout_timer = QTimer(self)
        self._hover_layout_timer.setSingleShot(True)
        self._hover_layout_timer.timeout.connect(self._refresh_hover_tooltip)
        for bar in (self.window_list.horizontalScrollBar(), self.window_list.verticalScrollBar()):
            bar.valueChanged.connect(self._queue_hover_refresh)
        # 安装事件过滤器处理鼠标离开
        self.window_list.viewport().installEventFilter(self)
        self.window_list.itemDoubleClicked.connect(self._on_item_clicked)
        self.window_list.itemClicked.connect(self._on_item_clicked)
        self.window_list.currentItemChanged.connect(self._on_current_item_changed)
        # 监听拖拽完成，自动切换到手动排序模式
        self.window_list.model().rowsMoved.connect(self._on_rows_moved)
        # 右键菜单：强制关闭等
        self.window_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.window_list.customContextMenuRequested.connect(self._show_window_context_menu)
        layout.addWidget(self.window_list)

        self._options_row = QHBoxLayout()
        outer_right = self.layout().contentsMargins().right()
        self._options_row.setContentsMargins(0, 0, SIDEBAR_ACTION_RIGHT_MARGIN - outer_right, 0)
        self._options_row.setSpacing(SIDEBAR_ACTION_SPACING)
        self.embed_checkbox = QCheckBox(t("window.embed_checkbox"))
        self.embed_checkbox.setChecked(self._embedded)
        self.embed_checkbox.stateChanged.connect(self._on_embed_checkbox_changed)
        self.embed_checkbox.setMinimumWidth(1)
        self.embed_checkbox.setIconSize(QSize(14, 14))
        self._options_row.addWidget(self.embed_checkbox)
        self.full_height_checkbox = QCheckBox(t("sidebar.full_height"))
        self.full_height_checkbox.setMinimumWidth(1)
        self.full_height_checkbox.setChecked(app_config.read_config().get('full_height_sidebar', False) is True)
        self.full_height_checkbox.clicked.connect(self._change_sidebar_height)
        self._options_row.addWidget(self.full_height_checkbox)
        self._options_row.addStretch()

        # Automatic sizing retains the historical GUI-scaled list size.
        self._list_font_pt = 0
        self._font_size = 12  # 默认字体大小
        # GUI Font 缩放比例（以 12px 为基准，1.0=Auto）。导航面板是全局单例、不在
        # 主窗口 findChildren 的缩放遍历里，需由主窗口显式下发，否则同一 GUI Font 下
        # 列表字号不跟着控制栏一起变大，看着偏小。见 apply_gui_font_scale()。
        self._gui_font_scale = 1.0

        # 设置按钮（小齿轮）：与导航选项同在一行，靠最右。
        # 用矢量绘制的齿轮图标（_make_git_tool_icon），避免 macOS 上 ⚙ 字形被渲染成
        # 彩色 emoji / 小点，保证清晰统一。
        self.settings_btn = QPushButton()
        self.settings_btn.setIconSize(QSize(16, 16))
        self.settings_btn.setToolTip(t("window.settings_tooltip"))
        self.settings_btn.setFixedSize(28, 24)
        self.settings_btn.clicked.connect(self._show_settings_menu)
        self._options_row.addWidget(self.settings_btn)

        layout.addLayout(self._options_row)

        if self._embedded:
            config = app_config.read_config()
            size = config.get('navigator_switch_font_size')
            self._switch_font_size = size if type(size) is int and size in _WindowSwitchMenu.FONT_SIZES else 0
            self._switch_on_hover = config.get('navigator_switch_on_hover', True) is True
            folded = bool(config.get('navigator_folded', False))
            self.set_folded(folded)
            self.fold_button.toggled.connect(self._toggle_fold)

    def _set_switch_font_size(self, size):
        if not app_config.update_config({'navigator_switch_font_size': size},
                                        description='navigator switch menu font size'):
            if self._folded_menu is not None:
                self._folded_menu.apply_window_font()
            QMessageBox.warning(self, t('msg.save_failed'), t('status.config_save_failed'))
            return
        for nav in {self, *main_window.MainWindow._iter_navigators()}:
            nav._switch_font_size = size
            if nav._folded_menu is not None:
                nav._folded_menu.apply_window_font()
            nav._measure_title_switcher()

    def _set_switch_on_hover(self, enabled):
        if not app_config.update_config({'navigator_switch_on_hover': enabled},
                                        description='navigator-switch-on-hover'):
            if self._folded_menu is not None:
                self._folded_menu.hover_action.setChecked(self._switch_on_hover)
            QMessageBox.warning(self, t('msg.save_failed'), t('status.config_save_failed'))
            return
        for nav in {self, *main_window.MainWindow._iter_navigators()}:
            nav._switch_on_hover = enabled
            if nav._folded_menu is not None:
                nav._folded_menu.hover_action.setChecked(enabled)

    def _show_folded_windows(self, *, from_hover=False):
        if self._folded_menu is not None:
            return
        hover = _WindowSwitchHover.current
        if from_hover:
            if hover and hover.panel is not self:
                return
            if hover is None:
                hover = _WindowSwitchHover(self)
        elif hover:
            hover.finish()
        button = self.window_menu_button
        button._clear_hover_block()
        menu = self._folded_menu = _WindowSwitchMenu(self)
        menu.setNoReplayFor(button)
        if self.in_title_slot and not self._toolbar_title.has_preferred_width:
            menu.setFixedWidth(button.width())

        def closed():
            if from_hover and hover.menu is menu:
                hover.menu_rect = menu.frameGeometry()
                hover.menu = None
            self._folded_menu = None
            button.update()
            button.block_hover_under_cursor()
            menu.deleteLater()

        menu.aboutToHide.connect(closed)

        def switch(action):
            ref = self._window_refs.get(action.data())
            if from_hover and (ref is not None or action in (menu.hover_action, menu.list_action)):
                hover.finish()
            if action is menu.list_action:
                host = self._pinned_window()
                if host is not None:
                    host.shortcut_actions["toggle_navigator"].trigger()
                return
            window = ref() if ref is not None else None
            if window is not None and not sip.isdeleted(window):
                self._switch_to_window(window)
        menu.triggered.connect(switch)
        if from_hover:
            hover.menu = menu
            menu.popup(hover.anchor.bottomLeft() + QPoint(0, 1))
        else:
            menu.popup(button.mapToGlobal(QPoint(0, button.height())))
        button.update()

    @property
    def in_title_slot(self):
        return self._toolbar_title is not None

    def set_title_slot(self, title):
        hover = _WindowSwitchHover.current
        if hover and hover.panel is self:
            hover.finish()
        if self._folded_menu is not None:
            self._folded_menu.close()
        if self._toolbar_title is not None and title is None:
            self._toolbar_title.set_switcher_width(None)
        if self._toolbar_viewport is not None:
            self._toolbar_viewport.removeEventFilter(self)
        self._toolbar_title = title
        self._toolbar_viewport = title.window()._toolbar_scroll.viewport() if title is not None else None
        if self._toolbar_viewport is not None:
            self._toolbar_viewport.installEventFilter(self)
        self.fold_button.setVisible(title is None)
        margin = 8 if title is None else 0
        self.layout().setContentsMargins(margin, margin, margin, margin)
        if title is None:
            self.window_menu_button.setMinimumWidth(1)
            self.window_menu_button.setMaximumWidth(QWIDGETSIZE_MAX)
            self.window_menu_button.setToolTip("")
            self.window_menu_button.setAccessibleDescription("")
        self._refresh_header_actions()

    def _measure_title_switcher(self):
        if not self.in_title_slot:
            return
        # Ask the same styled QMenu that lays out the numbered rows and footer.
        # Measure before hover so opening the popup does not move its anchor.
        menu = _WindowSwitchMenu(self)
        menu.ensurePolished()
        self._natural_menu_width = menu.sizeHint().width()
        menu.deleteLater()
        self._fit_title_switcher_width()

    def _fit_title_switcher_width(self):
        # Leave space for the two grips, color button and overflow control.
        available = min(self._toolbar_viewport.width(), self.screen().availableGeometry().width())
        width = min(self._natural_menu_width, max(48, available - 120))
        self._toolbar_title.set_switcher_width(width)
        if self._folded_menu is not None and not self._toolbar_title.has_preferred_width:
            self._folded_menu.setFixedWidth(width)

    def refresh_title_switcher(self):
        title = self._toolbar_title
        if title is None:
            return
        button = self.window_menu_button
        name = " ".join(title.accessibleName().splitlines()).replace("\t", " ")
        metrics = button.fontMetrics()
        # Icon, text gap, borders and the reserved output-marker column.
        chrome = button.iconSize().width() + 36
        width = max(title.width(), chrome + metrics.horizontalAdvance("…"))
        button.setFixedWidth(width)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        text = metrics.elidedText(name, Qt.TextElideMode.ElideRight, width - chrome)
        button.setText(text.replace("&", "&&"))
        button.setToolTip(f'<span style="white-space: pre">{escape(name)}</span>' if text != name else "")
        button.setAccessibleName(name)
        button.setAccessibleDescription(t("window.switch_window"))

    def _display_fold(self, folded):
        self.navigator_body.setVisible(not folded)
        self.window_menu_button.setVisible(folded)
        self._refresh_header_actions()

    def set_fold_shortcut_hint(self, shortcut):
        if shortcut != self._fold_shortcut_hint:
            self._fold_shortcut_hint = shortcut
            self._refresh_header_actions()

    def _refresh_header_actions(self):
        folded = self.fold_button.isChecked()
        verb = "show" if folded else "hide"
        full = (t(f"window.{verb}_window_list"), t("window.switch_window"))
        short = (t(f"window.{verb}_list_short"), t("window.switch_short"))
        shortcut = self._fold_shortcut_hint
        short_fold_full_switch = (short[0], full[1])
        style = Qt.ToolButtonStyle
        self._header_variants = (
            (full, style.ToolButtonTextBesideIcon),
            (short_fold_full_switch, style.ToolButtonTextBesideIcon),
            (short, style.ToolButtonTextBesideIcon),
            (short_fold_full_switch, style.ToolButtonTextOnly),
            (short, style.ToolButtonTextOnly), (short, style.ToolButtonIconOnly),
        )
        icons = ("caret_right" if folded else "caret_down", "windows")
        icon_px = self._sf(16)
        for button, name, kind in zip(self._header_buttons, full, icons):
            button.setAccessibleName(name)
            button.setIcon(_make_git_tool_icon(kind, self._theme['text'], icon_px))
            button.setIconSize(QSize(icon_px, icon_px))
        self.fold_button.setToolTip(f"{full[0]} ({shortcut})" if shortcut else full[0])
        self.fold_button.setAccessibleDescription(shortcut)
        if self.in_title_slot:
            self._measure_title_switcher()
            self.refresh_title_switcher()
            return
        # Measure translated labels at the current GUI font size once per change.
        self._header_widths = []
        for labels, button_style in self._header_variants[:-1]:
            width = 0
            for button, label in zip(self._header_buttons, labels):
                button.setToolButtonStyle(button_style)
                button.setText(label)
                button.ensurePolished()
                if button is self.fold_button or folded:
                    width += button.sizeHint().width()
            self._header_widths.append(width)
        self._header_mode = None
        self._fit_header_actions()

    def _fit_header_actions(self):
        if self.in_title_slot or not hasattr(self, '_header_widths'):
            return
        margins = self.layout().contentsMargins()
        available = (self.width() - margins.left() - margins.right() - self.group_move_grip.width()
                     - self._header_row.spacing() * (3 if self.fold_button.isChecked() else 2))
        if not self.maximize_all_btn.isHidden():
            available -= self.maximize_all_btn.width() + self._header_row.spacing()
        mode = next((i for i, width in enumerate(self._header_widths) if width <= available),
                    len(self._header_widths))
        if mode == self._header_mode:
            return
        self._header_mode = mode
        labels, button_style = self._header_variants[mode]
        for button, label in zip(self._header_buttons, labels):
            button.setText(label)
            button.setToolButtonStyle(button_style)

    def _toggle_fold(self, folded):
        self._display_fold(folded)
        app_config.update_config({'navigator_folded': folded})

    def set_folded(self, folded):
        with QSignalBlocker(self.fold_button):
            self.fold_button.setChecked(folded)
        self._display_fold(folded)


    def apply_language(self):
        """更新导航文字，保留窗口列表、搜索和勾选状态。"""
        if not self._embedded:
            self.setWindowTitle(t("window.navigator_title"))
            self._edge_tab.setAccessibleName(t("window.navigator_title"))
            self._edge_tab.sync_markers()
            self._edge_tab.update()
        if self._embedded:
            self._refresh_header_actions()
        else:
            self.title_label.setText(t("window.navigator_list_title"))
        self.group_move_grip.setToolTip(t("window.group_move_tooltip"))
        self.search_input.setPlaceholderText(t("window.search_placeholder"))
        self._no_matches.setText(t("window.no_matches"))
        self.maximize_all_btn.setAccessibleName(t("window.maximize_all"))
        self.maximize_all_btn.setToolTip(t("window.maximize_all"))
        self.settings_btn.setToolTip(t("window.settings_tooltip"))
        self.window_list._fit_drag_hint()
        self._measure_option_labels()

    def _measure_option_labels(self):
        embed, height = self.embed_checkbox, self.full_height_checkbox
        embed_name, height_name = t("window.embed_checkbox"), t("sidebar.full_height")
        embed.setAccessibleName(embed_name)
        embed.setToolTip(f"{embed_name}\n{t('window.embed_checkbox_tooltip')}")
        height.setAccessibleName(height_name)
        height.setToolTip(height_name)
        embed.ensurePolished()
        height.ensurePolished()
        short_height = t("sidebar.short_full_height")
        self._option_labels = []
        for left, right in ((embed_name, height_name), (embed_name, short_height),
                            (t("window.short_embed"), short_height), ("", short_height), ("", "↕")):
            embed.setIcon(QIcon() if left else self._embed_icon)
            embed.setText(left)
            height.setText(right)
            self._option_labels.append((left, right, embed.sizeHint().width() + height.sizeHint().width()))
        self._fit_option_labels()

    def _fit_option_labels(self):
        if not getattr(self, '_option_labels', None):
            return
        margins = self.layout().contentsMargins()
        available = (self.width() - margins.left() - margins.right() - self._options_row.contentsMargins().right()
                     - self.settings_btn.width() - 3 * self._options_row.spacing())
        left, right, _ = next((labels for labels in self._option_labels if labels[2] <= available),
                              self._option_labels[-1])
        if self.embed_checkbox.text() != left:
            self.embed_checkbox.setText(left)
            self.embed_checkbox.setIcon(QIcon() if left else self._embed_icon)
        self.full_height_checkbox.setText(right)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_header_actions()
        self._fit_option_labels()
        if self._resize_border:
            self._resize_border.fit_panel()
        if self._edge_tab:
            self._edge_tab.arm()

    def event(self, event):
        if self._passive_clicks and event.type() in (QEvent.Type.WindowDeactivate, QEvent.Type.Hide):
            handle = self.windowHandle()
            if handle is not None:
                handle.setFlag(Qt.WindowType.WindowDoesNotAcceptFocus, True)
        if event.type() == QEvent.Type.NonClientAreaMouseButtonRelease:
            tab = getattr(self, '_edge_tab', None)
            if tab:
                tab.stow_dropped_panel()
        return super().event(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        if self._edge_tab:
            # A title-bar drag can finish without ever entering the client area.
            tab = self._edge_tab
            dragging = event.spontaneous() and (
                QApplication.mouseButtons() & Qt.MouseButton.LeftButton
                or (tab._native_mouse_buttons and tab._native_mouse_buttons() & 1))
            # Linux window managers can own the whole title-bar gesture. Qt may
            # receive only the final move, with no mouse button reported.
            if tab.revealed_anchor:
                if dragging or not event.spontaneous() or tab._drag_sizes:
                    tab._restore_x11_reveal = False
                    tab.release_moved_anchor()
                elif QApplication.platformName() != 'cocoa':
                    if tab._hover_origin is not None or tab._reveal_client_position is not None:
                        # X11 may report the client position before the WM
                        # restores the decorated frame of the revealed window.
                        tab._placement_timer.start(120)
                    else:
                        tab.release_moved_anchor()
            if event.spontaneous() and tab.stow_dropped_panel():
                return
            if dragging:
                self._edge_tab.wait_for_visit = False
                self._edge_tab.guard_title_drag()
            self._edge_tab.arm()

    def _client_drag_active(self):
        return ((self._resize_border is not None and self._resize_border._resize_drag is not None)
                or getattr(getattr(self, 'title_label', None), '_drag_offset', None) is not None)

    def _sync_floating_visibility(self, state):
        tab = self._edge_tab
        # A background exposure check can expire while inactive. Returning
        # to the foreground need not produce a second native expose event.
        if state == Qt.ApplicationState.ApplicationActive and QApplication.platformName() == 'cocoa':
            tab._visibility_check.start()
        if state != Qt.ApplicationState.ApplicationActive:
            if self._client_drag_active():
                return
            if self._x11_focus and self._x11_focus.grabbed:
                self._x11_focus.deferred = True
                return
            if self.isVisible():
                self._show_on_activate = True
            tab._outside_since = None
            tab.timer.stop()
            tab.hover_timer.stop()
            tab.sync_background_visibility(state)
        elif self._show_on_activate:
            tab._background_hover = False
            tab._stop_background_checks()
            self._show_on_activate = False
            QWidget.setVisible(self, True)
            tab.arm()
        elif tab.docked_screen is not None:
            tab._health_timer.start(2500)
            tab._stop_background_checks()
            if tab._reveal_on_activate:
                tab._reveal_on_activate = False
                QTimer.singleShot(0, tab.reveal)
                return
            tab._restore_hover_guard()
            tab._handle_retries = 0
            if not tab.isVisible():
                tab._show_at_edge(tab)
            tab._sync_hover_timer()
        elif self.isVisible():
            tab.arm()

    def reset_handle_position(self, screen):
        """Explicit recovery on the invoking window's screen, preserving panel size."""
        tab = self._edge_tab
        if screen is None or tab is None or not tab.auto_hide or not tab.supports_edge_docking:
            return
        tab._dock_handle(screen, 'right', _navigator_work_area(screen).center())
        tab._highlight.start(1100)
        tab.update()

    def show_floating(self, *, wait_for_visit=True, restore_position=False):
        tab = self._edge_tab
        tab.wait_for_visit = wait_for_visit and not restore_position and tab.auto_hide
        # Stage Manager may inset a restored tool window while ordering it in.
        position = (self.pos() if (restore_position or not wait_for_visit) and self._edge_tab.auto_hide
                    and self.testAttribute(Qt.WidgetAttribute.WA_Moved) else None)
        if restore_position and tab.auto_hide and tab.supports_edge_docking and tab._saved_display:
            # Old desktop coordinates can now be on a different display or
            # nowhere at all. Respect an explicitly undocked panel on restart.
            screens = QApplication.screens()
            screen = next((s for s in screens if tab._display_id(s) == tab._saved_display), None)
            if screen is None:
                if isinstance(tab._saved_display, str) and tab._saved_display in tab._screen_positions:
                    tab._return_display = tab._saved_display
                screen = self.screen()
            tab._saved_display = None
            if screen is not None and tab._restore_position(screen):
                self.ensurePolished()
                self.winId()
                self._refresh_window_list()
                self._show_on_activate = False
                tab.stow(screen, tab.docked_edge, self.frameGeometry(), restore=True)
                tab._visibility_check.start()
                return
        if restore_position and position is not None and tab.supports_edge_docking:
            # Restore the handle without mapping the expanded panel, even when
            # the pointer starts inside the saved panel or the app is inactive.
            screen = QApplication.screenAt(position)
            if screen is not None:
                self.ensurePolished()
                self.winId()  # Obtain native frame margins before testing the edge.
                frame = self.frameGeometry()
                frame.moveTopLeft(position)
                edge = tab._edge_for_frame(frame, _navigator_work_area(screen))
                if edge:
                    self._refresh_window_list()
                    self._show_on_activate = False
                    tab.stow(screen, edge, frame, restore=True)
                    if QApplication.platformName() == 'cocoa':
                        tab._visibility_check.start()
                    return
        self.show()
        if self.isVisible():
            self.raise_()
        if position is not None and self.pos() != position:
            self.move(position)

    def enterEvent(self, event):
        super().enterEvent(event)
        # A native enter from the first placement can arrive after the window
        # manager has moved the navigator back to its restored position.
        if self._edge_tab and self.frameGeometry().contains(QCursor.pos()):
            self._edge_tab.wait_for_visit = False

    def leaveEvent(self, event):
        super().leaveEvent(event)
        tab = self._edge_tab
        if tab and tab.docked_screen is None and tab.timer.isActive():
            tab.check_pointer()

    def navigator_visible(self):
        return (self.isVisible() or self._show_on_activate or self._search_dismissed
                or (self._edge_tab is not None and self._edge_tab.docked_screen is not None))

    def setVisible(self, visible):
        self._search_dismissed = False
        tab = getattr(self, '_edge_tab', None)
        anchor = None
        if tab is not None and (not visible or tab.docked_screen is not None):
            if visible and tab.auto_hide and tab.docked_screen is not None:
                anchor = (tab.docked_screen, tab.docked_edge)
            if not visible:
                tab._hover_origin = None
                tab._outside_since = None
            tab.dismiss()
        if tab is not None:
            self._show_on_activate = bool(visible and QApplication.applicationState() != Qt.ApplicationState.ApplicationActive)
            if self._show_on_activate:
                tab.revealed_anchor = anchor
                tab._background_hover = bool(anchor and tab._hover_origin is not None)
                tab.sync_background_visibility()
                tab.arm()
                return
        super().setVisible(visible)
        if anchor:
            tab.revealed_anchor = anchor
            tab.arm()

    @staticmethod
    def supports_screen_edge_hiding():
        return not QApplication.platformName().startswith('wayland')

    @staticmethod
    def _save_edge_auto_hide(enabled):
        app_config.update_config({'navigator_edge_auto_hide': enabled}, description='navigator-edge-hide')

    def _set_edge_auto_hide(self, enabled):
        tab = self._edge_tab
        tab.auto_hide = enabled
        if not enabled:
            tab._set_drop_target(None)
            tab.revealed_anchor = None
            tab.reveal()
        tab.arm()
        self._save_edge_auto_hide(enabled)

    def _group_move_windows(self):
        """整组拖动的对象：当前列表里列出的全部窗口（内嵌面板即本屏窗口）；
        浮动面板自己也跟着走。"""
        wins = []
        for i in range(self.window_list.count()):
            w = self._resolve_window(self.window_list.item(i))
            if w is not None:
                wins.append(w)
        pinned = self._pinned_window()
        if pinned is not None and pinned not in wins:
            wins.append(pinned)
        if not self._embedded:
            wins.append(self)
        return wins

    def _window_thumbnail(self, wid):
        """拖影「迷你窗口」里的内容：对应窗口的缩略截图。"""
        from widgets import TabDragPreview
        ref = self._window_refs.get(wid)
        window = ref() if ref is not None else None
        if window is None or sip.isdeleted(window) or not window.isVisible():
            return None
        return window.grab().scaledToWidth(
            TabDragPreview.WIDTH * 2, Qt.TransformationMode.SmoothTransformation)

    def _merge_target(self, wid, pos):
        ref = self._window_refs.get(wid)
        src = ref() if ref else None
        dst = QApplication.topLevelAt(pos)
        if (src is dst or not isinstance(src, main_window.MainWindow)
                or not isinstance(dst, main_window.MainWindow)):
            return None
        if any(sip.isdeleted(w) or w._closing_in_progress or w._force_closing for w in (src, dst)):
            return None
        if (src.tab_widget.count() and dst.isVisible() and not dst.isMinimized()
                and dst.tab_widget.isVisible() and dst._tab_drop_strip_rect().contains(pos)):
            corner = dst.tab_widget.cornerWidget(Qt.Corner.TopRightCorner)
            if corner and corner.isVisible() and corner.rect().contains(corner.mapFromGlobal(pos)):
                return None
            return src, dst
        return None

    def _on_item_dropped_outside(self, wid, global_pos):
        """其他窗口的标签栏接收全部终端标签，其余落点沿用移动窗口的规则。"""
        pair = self._merge_target(wid, global_pos)
        if pair:
            src, dst = pair
            dst._merge_window_tabs(src, global_pos)
            return
        ref = self._window_refs.get(wid)
        window = ref() if ref is not None else None
        if window is None or sip.isdeleted(window):
            return
        try:
            if self.window().frameGeometry().contains(global_pos):
                return
        except Exception:
            logger.debug("_on_item_dropped_outside: suppressed", exc_info=True)
        if move_window_to_point(window, global_pos):
            self._force_refresh()

    def _move_window_to_screen(self, window, screen):
        if move_windows_to_screen([window], screen):
            self._force_refresh()

    @staticmethod
    def _visible_main_windows(app):
        # 获取所有 MainWindow 实例（排除已删除/正在关闭的窗口）
        # 强制关闭中的窗口已 hide() 但 sip 对象还未销毁 —— 它正处于不稳定状态，
        # 任何读取（windowTitle、x()、get_window_color()）都可能与底层
        # NSWindow detach/deleteLater 重入 → 段错误。
        windows = []
        for w in app.topLevelWidgets():
            try:
                if not isinstance(w, main_window.MainWindow):
                    continue
                if sip.isdeleted(w):
                    continue
                # 跳过正在关闭/已隐藏的窗口
                if getattr(w, '_closing_in_progress', False):
                    continue
                if getattr(w, '_force_closing', False):
                    continue
                if not w.isVisible():
                    continue
                windows.append(w)
            except Exception:
                continue  # 窗口已被删除/不稳定，跳过
        return windows

    @staticmethod
    def _can_maximize(window):
        if window.isFullScreen():
            return False
        if window.isMinimized() or not window.isMaximized():
            return True
        if QApplication.platformName() == 'cocoa':
            native = window._native_ns_window()
            return native is not None and (native.isMiniaturized() or not native.isZoomed())
        return False

    def _maximize_all_windows(self):
        app = QApplication.instance()
        windows = self._visible_main_windows(app)
        active = app.activeWindow()
        targets = iter(sorted(windows, key=lambda w: w is not active))
        cocoa = QApplication.platformName() == 'cocoa'
        # A second request from any navigator supersedes the previous batch.
        batch = object()
        app._navigator_maximize_batch = batch

        def is_current():
            return app._navigator_maximize_batch is batch

        def available(window):
            return (not sip.isdeleted(window) and window.isVisible()
                    and not getattr(window, '_closing_in_progress', False)
                    and not getattr(window, '_force_closing', False)
                    and not window.isFullScreen())

        def maximize_next():
            if not is_current():
                return
            for window in targets:
                if not available(window):
                    continue
                cancel_pending_placement(window)
                if not self._can_maximize(window):
                    continue
                if cocoa and window.isMaximized() and not window.isMinimized():
                    native = window._native_ns_window()
                    if native is not None and native.isVisible() and not native.isMiniaturized():
                        native.zoom_(None)
                elif not cocoa or not window.isMinimized():
                    _maximize_for_batch(window)
                # Give Qt time to dispatch input, layout and paint between windows.
                QTimer.singleShot(32, maximize_next)
                return

        def start_batch():
            if not is_current():
                return
            if not cocoa:
                maximize_next()
                return
            docked = []
            for window in windows:
                if available(window):
                    native = window._native_ns_window()
                    if window.isMinimized() or (native is not None and native.isMiniaturized()):
                        cancel_pending_placement(window)
                        docked.append(window)
            if not docked:
                maximize_next()
                return

            restored = tuple(docked)

            def settle_zoom():
                if is_current():
                    for window in restored:
                        if available(window):
                            _fit_restored_zoom(window)

            def restore_next(_restored=True):
                if not is_current():
                    return
                if docked:
                    _restore_from_dock(docked.pop(), is_current, restore_next)
                else:
                    # Restoring from the Dock can change the available screen
                    # area. Let that update arrive before zooming any window.
                    QTimer.singleShot(160, maximize_next)
                    QTimer.singleShot(500, settle_zoom)

            restore_next()

        # Let the settings menu close before resizing its host window.
        QTimer.singleShot(0, start_batch)

    def _set_maximize_button_visible(self, enabled):
        if not app_config.update_config({'navigator_show_maximize_button': enabled},
                                        description='navigator-maximize-button'):
            QMessageBox.warning(self, t('msg.save_failed'), t('status.config_save_failed'))
            return
        for nav in {self, *main_window.MainWindow._iter_navigators()}:
            nav._show_maximize_button = enabled
            for window in nav._hooked_windows:
                if not sip.isdeleted(window):
                    if enabled:
                        window.installEventFilter(nav)
                    else:
                        window.removeEventFilter(nav)
            nav._sync_maximize_button()

    def _sync_maximize_button(self, windows=None):
        show = False
        if self._show_maximize_button:
            if windows is None:
                windows = self._visible_main_windows(QApplication.instance())
            show = any(self._can_maximize(window) for window in windows)
        if show == self.maximize_all_btn.isHidden():
            self.maximize_all_btn.setVisible(show)
            self._fit_header_actions()

    def _show_settings_menu(self):
        """弹出设置菜单：排序、刷新和窗口操作。"""
        menu = QMenu(self)
        title = menu.addAction(t("window.sort_menu_label"))
        title.setEnabled(False)
        for mode, label in (
            ('time', t("window.sort_time")),
            ('name', t("window.sort_name")),
            ('manual', t("window.sort_manual")),
        ):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(self._sort_mode == mode)
            act.triggered.connect(lambda _checked=False, m=mode: self._set_sort_mode(m))
        menu.addSeparator()
        font_menu = menu.addMenu(t("window.switch_font_size"))
        choices = QActionGroup(font_menu)
        for size in (0, *_WindowSwitchMenu.FONT_SIZES):
            action = font_menu.addAction(f"{size} pt" if size else t("window.switch_font_auto"))
            action.setData(size)
            action.setCheckable(True)
            choices.addAction(action)
            action.setChecked(size == self._list_font_pt)
        choices.triggered.connect(lambda action: self._set_list_font_size(action.data()))
        menu.setToolTipsVisible(True)
        for label, tip, checked, toggle in (
            ("window.compact_display", "window.compact_tooltip", self._compact_mode, self._toggle_compact_mode),
            ("window.quick_close", "window.quick_close_tooltip", self._quick_close, self._on_quick_close_changed),
        ):
            action = menu.addAction(t(label))
            action.setCheckable(True)
            action.setChecked(checked)
            action.setToolTip(t(tip))
            action.triggered.connect(toggle)
        owner = self._pinned_window() or next(iter(self._visible_main_windows(QApplication.instance())), None)
        if owner is not None:
            owner._add_toolbar_switcher_action(menu)
        if self._edge_tab is not None and self._edge_tab.supports_edge_docking:
            auto_hide = menu.addAction(t("window.edge_auto_hide"))
            auto_hide.setCheckable(True)
            auto_hide.setChecked(self._edge_tab.auto_hide)
            auto_hide.triggered.connect(self._set_edge_auto_hide)
        show_maximize = menu.addAction(t("window.show_maximize_button"))
        show_maximize.setCheckable(True)
        show_maximize.setChecked(self._show_maximize_button)
        show_maximize.triggered.connect(self._set_maximize_button_visible)
        menu.addSeparator()
        refresh_act = menu.addAction(t("window.refresh"))
        refresh_act.triggered.connect(self._force_refresh)
        menu.addSeparator()
        maximize_act = menu.addAction(t("window.maximize_all"))
        maximize_act.triggered.connect(self._maximize_all_windows)
        menu.exec(self.settings_btn.mapToGlobal(QPoint(0, self.settings_btn.height())))
        if not sip.isdeleted(menu):
            menu.deleteLater()

    def _on_embed_checkbox_changed(self, state):
        """勾选/取消「嵌入到侧栏」：在内嵌与浮动之间切换停靠方式（全局，自动记住）。"""
        checked = (state == Qt.CheckState.Checked.value)
        main_window.MainWindow._set_navigator_dock_mode('embed' if checked else 'float')

    def _change_sidebar_height(self, enabled):
        owner = self._pinned_window() or next(iter(self._visible_main_windows(QApplication.instance())), None)
        if owner is not None:
            owner._set_full_height_sidebar(enabled)
            self.full_height_checkbox.setChecked(owner._full_height_sidebar)
        else:
            self.full_height_checkbox.setChecked(app_config.read_config().get('full_height_sidebar', False) is True)

    def _set_sort_mode(self, mode: str):
        """设置排序方式（时间/名称/手动），更新拖拽提示并刷新列表。"""
        if mode not in ('time', 'name', 'manual'):
            return
        self._sort_mode = mode
        self.window_list.show_drag_hint(mode == 'manual')
        if mode == 'manual':
            self._save_manual_order()
        # 同步排序模式到所有窗口的导航面板并刷新（_broadcast_sort_state 也会刷新自身）
        self._broadcast_sort_state()

    def _on_rows_moved(self):
        """拖拽排序完成后自动切换到手动模式并保存顺序"""
        if self._sort_mode != 'manual':
            self._sort_mode = 'manual'
            self.window_list.show_drag_hint(True)
        self._save_manual_order()
        # 同步到所有窗口的导航面板（含自身，用于刷新序号前缀）。
        # 延迟到事件循环下一拍执行，避免在 rowsMoved 回调内 clear/重建模型导致重入。
        QTimer.singleShot(0, self._broadcast_sort_state)

    def _broadcast_sort_state(self):
        """把当前排序模式 + 手动顺序同步到所有导航面板并刷新，使多窗口列表保持一致。"""
        self._save_navigator_config()
        for nav in main_window.MainWindow._iter_navigators():
            try:
                if nav is not self:
                    nav._persisted_order = list(self._persisted_order)
                    nav._sort_mode = self._sort_mode
                    nav._manual_order = list(self._manual_order)
                    try:
                        nav.window_list.show_drag_hint(self._sort_mode == 'manual')
                    except Exception:
                        logger.debug("_broadcast_sort_state: suppressed exception", exc_info=True)
                nav._force_refresh()
            except Exception:
                logger.debug("_broadcast_sort_state: suppressed exception", exc_info=True)

    def _resolve_window(self, item):
        """从 QListWidgetItem 安全地拿回对应的 MainWindow。

        永远只读 item.data() 中的 id（Python int），再用 weakref 字典查活的对象。
        这样即使底层 C++ 已被释放，也只会拿到 None 而不会段错误。
        """
        if item is None:
            return None
        wid = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(wid, int):
            return None
        ref = self._window_refs.get(wid)
        if ref is None:
            return None
        window = ref()
        if window is None:
            # 弱引用已失效 → 清理映射
            self._window_refs.pop(wid, None)
            return None
        try:
            if sip.isdeleted(window):
                self._window_refs.pop(wid, None)
                return None
        except Exception:
            return None
        return window

    def _save_manual_order(self):
        """Apply the new row order only to the global slots shown in this list."""
        live = {w._workspace_id: w for w in self._cached_windows if not sip.isdeleted(w)}
        moved = []
        for row in range(self.window_list.count()):
            item = self.window_list.item(row)
            window = self._resolve_window(item)
            if window is not None and not item.isHidden():
                moved.append(window._workspace_id)
        moved_keys = set(moved)
        replacements = iter(moved)
        ordered = [next(replacements) if key in moved_keys else key for key in live]
        self._manual_order = [id(live[key]) for key in ordered]

        # A hidden workspace can reappear later. Keep its saved slot while
        # replacing the live slots, then append any newly created windows.
        hidden = {w._workspace_id for w in QApplication.topLevelWidgets()
                  if isinstance(w, main_window.MainWindow) and not w.isVisible()
                  and not w._closing_in_progress and not w._force_closing}
        current = iter(ordered)
        self._persisted_order = [next(current) if key in live else key
                                 for key in dict.fromkeys(self._persisted_order)
                                 if key in live or key in hidden or main_window.MainWindow._workspace_restore_pending]
        self._persisted_order.extend(current)

    def _toggle_compact_mode(self, compact: bool):
        """切换简洁显示模式（所有窗口的导航面板共用此设置）"""
        self._apply_compact_mode(compact)
        self._save_navigator_config()
        # 广播到其它导航面板（浮动 + 各窗口内嵌），保持全局一致
        for nav in main_window.MainWindow._iter_navigators():
            if nav is self:
                continue
            try:
                nav._apply_compact_mode(compact)
            except Exception:
                logger.debug("_toggle_compact_mode: suppressed exception", exc_info=True)

    def _apply_compact_mode(self, compact: bool):
        """同步外部设置的简洁显示状态：更新内部标志并刷新列表。"""
        if self._compact_mode == compact:
            return
        self._compact_mode = compact
        self._force_refresh()

    def _sf(self, px: int) -> int:
        """按 GUI Font 缩放一个像素字号，最小 8px（与主窗口 _scale_gui_font_sizes 同思路）。"""
        return max(8, round(px * self._gui_font_scale))

    def apply_gui_font_scale(self, scale: float):
        """接收主窗口下发的 GUI Font 缩放比例并重刷整个面板字号。

        导航面板是全局单例，不在主窗口 findChildren 的缩放遍历内，必须显式下发，
        否则列表字号不跟随 GUI Font，与控制栏字号对不上（看着偏小）。"""
        try:
            scale = float(scale)
        except (TypeError, ValueError):
            return
        if scale <= 0:
            scale = 1.0
        if abs(scale - self._gui_font_scale) < 1e-3:
            return
        self._gui_font_scale = scale
        # 整块面板样式（标题/搜索/勾选框/按钮/列表）都按新比例重算
        self._apply_style()

    def _set_list_font_size(self, size):
        if not app_config.update_config({'navigator_list_font_pt': size},
                                        description='navigator list font size'):
            QMessageBox.warning(self, t('msg.save_failed'), t('status.config_save_failed'))
            return
        for nav in {self, *main_window.MainWindow._iter_navigators()}:
            nav._list_font_pt = size
            nav._apply_list_font_size()

    def _apply_list_font_size(self):
        """按当前主题 + 字号设置列表样式"""
        th = self._theme
        # 列表项基准 16px：比控制栏按钮字号（14px）大两号（用户点名要的），
        # 再按 GUI Font 缩放（14pt 时约 19px）。
        size = (f"{self._list_font_pt}pt" if self._list_font_pt
                else f"{self._sf(max(self._font_size, 14) + 2)}px")
        self.window_list.setStyleSheet(f"""
            QListWidget {{
                background-color: {th['bg_medium']};
                border: 1px solid {th['border']};
                border-radius: 4px;
                font-size: {size};
                outline: none;
            }}
            QListWidget::item {{
                padding: 8px;
                border-bottom: 1px solid {th['bg_light']};
                border-radius: 4px;
            }}
            QListWidget::item:selected {{
                background-color: {th['bg_light']};
            }}
            QScrollBar, QScrollBar::add-page, QScrollBar::sub-page,
            QAbstractScrollArea::corner {{ background: transparent; border: none; }}
            QScrollBar:vertical {{ width: 10px; margin: 0; }}
            QScrollBar:horizontal {{ height: 10px; margin: 0; }}
            QScrollBar::handle {{ background: {th['border']}; border-radius: 3px; }}
            QScrollBar::handle:vertical {{ min-height: 24px; margin: 0 2px; }}
            QScrollBar::handle:horizontal {{ min-width: 24px; margin: 2px 0; }}
            QScrollBar::handle:hover, QScrollBar::handle:pressed {{ background: {th['text_dim']}; }}
            QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; border: none; }}
        """)
        self.window_list.doItemsLayout()
        self.window_list.sync_pulse()

    def window_display_name(self, window):
        """Return the navigator name without the list's sorting-position prefix."""
        alias = self._folder_aliases.get(self._folder_key(window))
        if alias:
            return alias
        title = window.windowTitle()
        return self._extract_folder_name(title, window) if self._compact_mode else title

    def _extract_folder_name(self, title: str, window=None) -> str:
        """优先使用窗口工作目录，缺少目录时才解析标题。"""
        cwd = getattr(window, '_window_cwd', None)
        if cwd:
            return os.path.basename(os.path.normpath(cwd)) or cwd

        # 先去掉 " - Smart Terminal" 后缀
        if " - Smart Terminal" in title:
            title = title.split(" - Smart Terminal")[0]

        # SSH 远程会话：标题格式 "SSH: {host}"，host 本身可能含 "-"
        # （例如 Zhiyuan-Ubuntu-Server），必须整段保留，不能再按 "-" 拆。
        if title.startswith("SSH: "):
            return title[len("SSH: "):].strip() or title.strip()

        # 尝试找到最后一个 "-" 或 ")-" 之后的部分作为文件夹名
        # 格式如 "Claude Opus (with proxy)-stellar_markdown"
        if ")-" in title:
            folder_name = title.split(")-")[-1].strip()
        elif "-" in title:
            # 可能没有括号，直接用最后一个 "-" 分割
            folder_name = title.split("-")[-1].strip()
        else:
            folder_name = None

        return folder_name if folder_name else title.strip()

    def _force_refresh(self):
        """强制刷新窗口列表"""
        # An empty list is a valid snapshot when the last window disappears.
        self._last_window_info = None
        self._refresh_window_list()

    def set_embedded_list_height(self, h):
        """内嵌模式下设置窗口列表高度（拖拽手柄调用）。返回实际生效的高度。"""
        if not self._embedded:
            return self._embedded_list_height
        h = max(self.EMBED_LIST_MIN_H, int(h))
        self._embedded_list_height = h
        self.window_list.preferred_height = h
        self.window_list.setMaximumHeight(h)
        self.window_list.updateGeometry()
        return h

    def embedded_list_height(self):
        return self._embedded_list_height

    def _on_window_title_changed(self):
        # Compact labels and tooltips use the directory. Name sorting still
        # depends on the title even when the visible label stays the same.
        window = self.sender()
        if self._compact_mode and id(window) in self._shared_folder_ids:
            self._sync_row_labels(self._cached_windows)
            self._queue_hover_refresh()
            if self._folded_menu is not None:
                self._folded_menu._sync_actions()
        # Compact rows can keep their labels while their searchable titles change.
        if self._compact_mode and self.search_input.text().strip():
            self._filter_window_list(self.search_input.text(), preserve=True)
        if (self._sort_mode != 'name' and self._last_window_info
                and window in self._cached_windows and window.isVisible()
                and not getattr(window, '_closing_in_progress', False)
                and not getattr(window, '_force_closing', False)):
            index = self._cached_windows.index(window)
            previous = self._last_window_info[index]
            cwd = getattr(window, '_window_cwd', None)
            if self._compact_mode and cwd and previous[4] == cwd:
                return
            current = self._last_window_info.copy()
            current[index] = _window_list_info([window], self._compact_mode)[0]
            if self._update_changed_labels(self._cached_windows, current):
                return
        self._refresh_window_list()

    def _check_and_refresh(self):
        """轻量级检查，只在必要时刷新"""
        app = QApplication.instance()
        if not app:
            return

        # Use the same closing-window exclusions as the rebuild. Compare identities
        # before reading cached Qt objects, even when a replacement keeps the count.
        visible = self._visible_main_windows(app)
        if {id(w) for w in visible} != {id(w) for w in self._cached_windows}:
            self._refresh_window_list()
            return

        # 检查窗口标题/颜色/所在屏幕是否变化
        try:
            current_info = _window_list_info(self._cached_windows, self._compact_mode)
        except Exception:
            # 窗口在遍历过程中被删除
            self._refresh_window_list()
            return
        if current_info != self._last_window_info:
            self._refresh_window_list()

    def _on_hooked_window_destroyed(self):
        """Wait for Qt to finish destroying the window before rebuilding the list."""
        QTimer.singleShot(
            0, lambda: None if sip.isdeleted(self) else self._check_and_refresh())

    def _activate_search(self, reason):
        # Change the native hint in place. QWidget.setWindowFlag would remap the panel.
        if not self._embedded:
            handle = self.windowHandle()
            if handle is not None:
                if handle.flags() & Qt.WindowType.WindowDoesNotAcceptFocus:
                    handle.setFlag(Qt.WindowType.WindowDoesNotAcceptFocus, False)
                handle.requestActivate()
        self.search_input.setFocus(reason)

    @property
    def search_active(self):
        return self._search_layout is not None

    def navigator_enabled(self):
        # A temporary search must not enable the floating panel on next launch.
        return self._search_layout != 'hidden' and self.navigator_visible()

    def focus_search(self):
        # Repeating the shortcut selects the query without replacing the snapshot.
        self._cancel_search_activation()
        if not self.search_active:
            self._original_search = self.search_input.text()
            if self._embedded:
                host = self._pinned_window()
                if not host._file_sidebar_open() and not host._nav_sidebar_preview:
                    self._search_layout = 'preview'
                    host._toggle_nav_sidebar_preview()
                else:
                    self._search_layout = 'folded' if self.fold_button.isChecked() else 'expanded'
                    self.set_folded(False)
                    host._sync_embedded_nav()
            else:
                if self._edge_tab.docked_screen is not None:
                    self._search_layout = 'stowed'
                elif self._search_dismissed:
                    self._search_layout = 'dismissed'
                elif self.isMinimized():
                    self._search_layout = 'minimized'
                else:
                    self._search_layout = 'visible' if self.navigator_visible() else 'hidden'
                self.show_floating()
                if self.isMinimized():
                    self.showNormal()
        self._activate_search(Qt.FocusReason.ShortcutFocusReason)
        self._begin_keyboard_navigation()
        self.search_input.selectAll()

    def _finish_shortcut_search(self):
        layout = self._search_layout
        if layout is None:
            return
        self._cancel_search_activation()
        self._search_layout = None
        self.search_input.setText(self._original_search)
        if self._embedded:
            host = self._pinned_window()
            if host is None:
                return
            if layout == 'preview' and host._nav_sidebar_preview:
                host._toggle_nav_sidebar_preview()
            else:
                if layout == 'folded':
                    self.set_folded(True)
                host._sync_embedded_nav()
        elif layout in ('hidden', 'dismissed'):
            self.hide()
            self._search_dismissed = layout == 'dismissed'
        elif layout == 'minimized':
            self.showMinimized()
        elif layout == 'stowed' and self.isVisible():
            edge = self._edge_tab.edge()
            if edge:
                self._edge_tab.stow(self.screen(), edge, self.frameGeometry())

    def _check_search_focus(self):
        if sip.isdeleted(self) or not self.search_active or self._pending_search is not None:
            return
        focus = QApplication.focusWidget()
        if focus is None or not self.isAncestorOf(focus):
            self._finish_shortcut_search()

    def _dismiss_search(self):
        window = self._pinned_window() or self._viewed_window()
        if self.search_active:
            self._finish_shortcut_search()
        elif self.search_input.text():
            self.search_input.clear()
            return
        elif self._embedded:
            if window is not None and window.nav_panel is self and window._nav_sidebar_preview:
                window._toggle_nav_sidebar_preview()
            else:
                self.set_folded(True)
                if window is not None and window.nav_panel is self:
                    window._sync_embedded_nav()
        else:
            edge = self._edge_tab.edge()
            if edge:
                self._edge_tab.stow(self.screen(), edge, self.frameGeometry())
            else:
                # Closing disables the navigator globally. Keep it available
                # for the next toggle without changing the saved preference.
                self.hide()
                self._search_dismissed = True
        if window is not None:
            self._activate_window(window)
            self._focus_window_terminal(window)

    def _search_key(self, event):
        key = event.key()
        if (event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
                or key not in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return,
                               Qt.Key.Key_Enter, Qt.Key.Key_Escape)):
            return False
        event.accept()
        arrows = (Qt.Key.Key_Up, Qt.Key.Key_Down)
        if event.type() == QEvent.Type.ShortcutOverride or (event.isAutoRepeat() and key not in arrows):
            return True
        listing = self.window_list
        if key == Qt.Key.Key_Escape:
            self._dismiss_search()
        elif key in arrows:
            self._cancel_search_activation()
            self._begin_keyboard_navigation()
            step = 1 if key == Qt.Key.Key_Down else -1
            count = listing.count()
            row = listing.currentRow()
            if row < 0 and step < 0:
                row = 0
            # At most one pass, even when filtering hides every row.
            for _ in range(count):
                row = (row + step) % count
                if not listing.isRowHidden(row):
                    listing.setCurrentRow(row)
                    listing.scrollToItem(listing.item(row))
                    break
        else:
            item = listing.currentItem()
            if item is not None and not item.isHidden():
                self._on_item_clicked(item)
        return True

    def _search_rank(self, item, keywords, query):
        """Prefer an exact window number, then names, then incidental path matches."""
        window = self._resolve_window(item)
        if window is None:
            return None
        if query.isdecimal() and query == item.data(_NAV_NUMBER_ROLE):
            return -1
        title = window.windowTitle()
        # Remove app chrome from both the displayed label and the path fallback.
        # Leave actual directory names and user aliases intact.
        display = self.window_display_name(window)
        label = item.text()
        clean_title = title.removesuffix(' - Smart Terminal')
        if display == title and clean_title != title:
            display = clean_title
            label = label.replace(title, clean_title, 1)
        names = (display.casefold(), clean_title.casefold())
        if query in names:
            return 0
        if any(name.startswith(query) for name in names):
            return 1
        if all(any(word in name for name in names) for word in keywords):
            return 2
        fields = (label, clean_title, str(window._window_cwd or ''))
        haystack = '\n'.join(fields).casefold().replace('\\', '/')
        if all(word in haystack for word in keywords):
            return 3
        # Keep numbers, short queries, paths and multi-word searches literal.
        if len(query) < 3 or not query.isalnum() or query.isdecimal():
            return None
        # Match each name separately, without spanning unrelated path components.
        fuzzy = False
        for name in dict.fromkeys(names):
            letters = iter(name)
            if not all(char in letters for char in query):
                continue
            initials = ''.join(word[0] for word in re.findall(r'[^\W_]+', name))
            if initials.startswith(query):
                return 4
            fuzzy = True
        return 5 if fuzzy else None

    def _filter_window_list(self, text: str, *, preserve=False):
        """Select the best match without changing manual order or numbering."""
        if not preserve:
            self._cancel_search_activation()
        keywords = text.casefold().replace('\\', '/').split()
        query = ' '.join(keywords)
        best, best_rank = None, math.inf
        for i in range(self.window_list.count()):
            item = self.window_list.item(i)
            rank = self._search_rank(item, keywords, query) if keywords else 0
            item.setHidden(rank is None)
            if rank is not None and rank < best_rank:
                best, best_rank = item, rank
        self._no_matches.setVisible(bool(keywords) and best is None)
        current = self.window_list.currentItem()
        if keywords and (not preserve or current is None or current.isHidden()):
            self.window_list.setCurrentItem(best)
            if best is not None:
                self.window_list.scrollToItem(best)
        elif not keywords and not preserve:
            viewed = self._items_by_window.get(self.window_list.viewed_window_id)
            if viewed is not None:
                self.window_list.setCurrentItem(viewed)
        self.window_list.sync_pulse()
        self._queue_hover_refresh()

    def apply_theme(self, theme: dict):
        """应用主题配色（themes.THEMES 的一项）并重刷所有子控件样式。"""
        if not theme:
            return
        self._theme = theme
        self._apply_style()
        self.window_list.itemDelegate().clear_clipped_tooltip()
        self._queue_hover_refresh()
        # 列表项的文字色/淡化底色是按主题算出来的画刷，不吃 QSS：
        # 切主题后必须重算，否则浅色列表里留着深色主题算出的深底
        try:
            self._update_all_item_colors()
        except Exception:
            logger.debug("apply_theme: item colours failed", exc_info=True)

    def _apply_style(self):
        """按 self._theme 重设面板及所有子控件的样式。"""
        th = self._theme
        # hover 落在 accent 背景上时文字固定用白色，深浅主题下都有足够对比度
        self.setStyleSheet(f"""
            QWidget {{
                background-color: {th['bg_dark']};
                border: 1px solid {th['border']};
                border-radius: 8px;
            }}
            QLabel {{
                border: none;
            }}
            QPushButton {{
                background-color: {th['bg_lighter']};
                border: none;
                border-radius: 4px;
                padding: 6px 12px;
                color: {th['text']};
                font-size: {self._sf(12)}px;
            }}
            QPushButton:hover {{
                background-color: {th['accent']};
                color: #ffffff;
            }}
            QToolButton#navigatorDisclosure, QToolButton#navigatorSwitcher {{
                background: transparent;
                border: 1px solid transparent;
                border-radius: 5px;
                padding: 3px 2px;
                color: {th['text']};
                font-size: {self._sf(12)}px;
            }}
            QToolButton#navigatorDisclosure {{ font-weight: bold; }}
            QToolButton#navigatorSwitcher {{
                padding-right: 20px;
                background: {th['bg_medium']};
                border-color: {th['border']};
            }}
            QToolButton#navigatorDisclosure:hover {{
                background: {th['bg_hover']};
            }}
            QToolButton#navigatorSwitcher:hover {{
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 {th['bg_hover']}, stop:1 {th['bg_lighter']});
                border-color: {th['accent']};
            }}
            QToolButton#navigatorDisclosure:focus, QToolButton#navigatorSwitcher:focus {{
                border-color: {th['accent']};
            }}
        """)

        if self._embedded:
            self._refresh_header_actions()
        else:
            self._edge_tab.update()
            self.title_label.setStyleSheet(
                f"color: {th['accent']}; font-weight: bold; font-size: {self._sf(13)}px;")
        self.group_move_grip.set_colors(th['text_dim'], th['accent'])
        self.window_list.indicator_color = QColor(th['accent'])
        self.window_list.waiting_color = waiting_input_color(th)
        self.window_list.output_color = QColor('#486581' if th.get('is_light_theme') else '#a6b9d2')
        self.window_list.ghost_theme = dict(th)
        if self._edge_tab:
            self._edge_tab._fade.stop()  # Discard any target color from the previous theme.
            self._edge_tab.sync_markers()

        self._no_matches.setStyleSheet(
            f"background: transparent; color: {th['text_dim']}; border: none; font-size: {self._sf(13)}px;")
        self.search_input.setStyleSheet(f"""
            QLineEdit {{
                background-color: {th['bg_medium']};
                border: 1px solid {th['border']};
                border-radius: 4px;
                padding: 4px 8px;
                color: {th['text']};
                font-size: {self._sf(12)}px;
            }}
            QLineEdit:focus {{
                border-color: {th['accent']};
            }}
        """)

        # 勾选框：必须把 ::indicator 的外观（边框/背景/选中态）全部定义掉，
        # 否则 Qt 会退回原生风格画指示器，与主题背景叠在一起非常突兀。
        nav_checkbox_style = f"""
            QCheckBox {{
                color: {th['text_dim']};
                font-size: {self._sf(11)}px;
                border: none;
            }}
            QCheckBox::indicator {{
                width: 14px;
                height: 14px;
                border: 2px solid {th['border']};
                border-radius: 3px;
                background-color: {th['bg_medium']};
            }}
            QCheckBox::indicator:hover {{
                border-color: {th['accent']};
            }}
            QCheckBox::indicator:checked {{
                border-color: {th['accent']};
                background-color: {th['accent']};
            }}
        """
        self.embed_checkbox.setStyleSheet(nav_checkbox_style)
        self.full_height_checkbox.setStyleSheet(nav_checkbox_style)

        # 齿轮图标颜色：深色主题用固定浅灰，浅色主题跟随次要文字色
        icon_color = th['text_dim'] if th.get('is_light_theme') else '#c8c8d8'
        self._embed_icon = _make_git_tool_icon("sidebar", icon_color, 14)
        self._measure_option_labels()
        self.settings_btn.setIcon(_make_git_tool_icon('gear', icon_color, 16))
        self.maximize_all_btn.setIcon(_make_git_tool_icon('maximize_all', icon_color, 16))
        button_style = f"""
            QPushButton {{
                background-color: {th['bg_lighter']};
                border: none;
                border-radius: 4px;
            }}
            QPushButton:hover {{
                background-color: {th['bg_hover']};
            }}
        """
        self.settings_btn.setStyleSheet(button_style)
        self.maximize_all_btn.setStyleSheet(button_style)

        self.window_list.drag_hint_label.setStyleSheet(
            f"color: {th['accent']}; font-size: {self._sf(10)}px; border: none;")

        self.window_list._fit_drag_hint()

        # 列表样式依赖主题 + 字号，统一走 _apply_list_font_size
        self._apply_list_font_size()

    def bind_number_shortcuts(self, owner, modifier, action_sequences):
        reserved = {QKeySequence(seq).toString() for seq in action_sequences if seq}
        if not hasattr(self, "_number_shortcuts"):
            self._number_shortcuts = {}
            for number in range(1, 10):
                shortcut = QShortcut(owner)
                shortcut.setAutoRepeat(False)
                shortcut.activated.connect(lambda n=number: self._switch_by_number(n))
                self._number_shortcuts[number] = shortcut
        for number, shortcut in self._number_shortcuts.items():
            key = QKeySequence(f"{modifier}+{number}" if modifier else "")
            shortcut.setKey(key)
            shortcut.setEnabled(bool(modifier) and key.toString() not in reserved)
        self._last_window_info = None

    def _switch_by_number(self, number):
        self._refresh_window_list()
        if 1 <= number <= len(self._cached_windows):
            self._switch_to_window(self._cached_windows[number - 1])

    def _ordered_main_windows(self, app):
        """Return the global navigator order before search and screen filtering."""
        windows = self._visible_main_windows(app)
        if self._sort_mode == 'time':
            windows.sort(key=lambda w: (w.get_created_time(), w._workspace_id))
        elif self._sort_mode == 'name':
            windows.sort(key=lambda w: (self._folder_aliases.get(self._folder_key(w)) or w.windowTitle(),
                                        w.get_created_time(), w._workspace_id))
        elif self._sort_mode == 'manual':
            order = self._persisted_order or self._manual_order
            ranks = {key: idx for idx, key in enumerate(order)}

            def manual_sort_key(window):
                key = window._workspace_id if self._persisted_order else id(window)
                # Unranked windows follow creation order, independent of activation.
                return ranks.get(key, len(order)), window.get_created_time(), window._workspace_id

            windows.sort(key=manual_sort_key)
        return windows

    def _sync_row_labels(self, windows):
        # Group before filtering so typing never changes the names or numbering.
        groups = {}
        self._shared_folder_ids.clear()
        for number, window in enumerate(windows, 1):
            item = self._items_by_window.get(id(window))
            if item is None or sip.isdeleted(window):
                continue
            name = self.window_display_name(window)
            path = Path(window._window_cwd) if window._window_cwd else None
            groups.setdefault(name, {}).setdefault(path, []).append((item, number, window))

        for name, folders in groups.items():
            paths = folders.keys() - {None}
            labels = {}
            if len(paths) > 1:
                # For identical aliases under one parent, include the folder too.
                parents = {path.parent for path in paths}
                parts = {path: (path.parent if len(parents) == len(paths) else path).parts
                         for path in paths}
                for path, components in parts.items():
                    for depth in range(1, len(components) + 1):
                        suffix = components[-depth:]
                        if all(other == path or peer[-depth:] != suffix for other, peer in parts.items()):
                            labels[path] = f"{name} · {Path(*suffix)}"
                            break
            for path, rows in folders.items():
                base = labels.get(path, name)
                tabs = {}
                if path and len(rows) > 1:
                    for _, _, window in rows:
                        index = window.tab_widget.currentIndex()
                        tabs[id(window)] = window._editable_tab_title(index) if index >= 0 else ''
                    self._shared_folder_ids.update(tabs)
                distinct = len(set(tabs.values())) > 1
                for item, number, window in rows:
                    tab = tabs.get(id(window)) if distinct else None
                    label = f"{base} · {tab}" if tab and tab != name else base
                    self._set_row_label(item, number, label, path)

    def _set_row_label(self, item, number, name, path):
        # Embedded panels can omit windows on other screens, leaving gaps.
        item.setData(_NAV_NUMBER_ROLE, str(number))
        item.setText(f"{number}. {name}")
        shortcut = getattr(self, "_number_shortcuts", {}).get(number)
        keys = ""
        if shortcut and shortcut.isEnabled():
            keys = shortcut.key().toString(QKeySequence.SequenceFormat.NativeText)
        folder = " ".join(str(path).splitlines()) if path else ""
        item.setData(_NAV_TIP_ROLE, (keys, folder))
        item.setToolTip("   ".join(filter(None, (keys, folder))))

    def _update_changed_labels(self, windows, current):
        """Keep existing items when only titles or directories have changed."""
        previous = self._last_window_info
        if not previous or len(previous) != len(current):
            return False
        changed = False
        for old, new in zip(previous, current):
            if old == new:
                continue
            # Identity/order, color and screen membership require a full layout.
            if old[0] != new[0] or old[2:4] != new[2:4]:
                return False
            if new[0] in self._items_by_window:
                changed = True
        self._last_window_info = current
        if changed:
            # A rename can also remove or add a suffix on an unchanged peer.
            self._sync_row_labels(windows)
            if self.search_input.text().strip():
                self._filter_window_list(self.search_input.text(), preserve=True)
            else:
                self._queue_hover_refresh()
            if self._folded_menu is not None:
                self._folded_menu._sync_actions()
            if self._embedded:
                self._measure_title_switcher()
        return True

    def _refresh_window_list(self):
        """刷新窗口列表（优化：只在变化时更新）"""
        app = QApplication.instance()
        if not app:
            return

        try:
            windows = self._ordered_main_windows(app)
        except Exception:
            # A window can disappear while its sort key is read.
            self._last_window_info = None
            return

        # 给新出现的窗口挂标题/销毁信号（每窗口只挂一次），把变化即时推过来；
        # 接收方是本面板，面板销毁时 Qt 自动断开这些连接
        for w in windows:
            if w in self._hooked_windows:
                continue
            try:
                w.navigator_output_changed.connect(self._update_status_row)
                w.navigator_attention_changed.connect(self._update_status_row)
                w.navigator_tasks_changed.connect(self._update_status_row)
                w.windowTitleChanged.connect(self._on_window_title_changed)
                w.destroyed.connect(self._on_hooked_window_destroyed)
                if self._show_maximize_button:
                    w.installEventFilter(self)
                self._hooked_windows.add(w)
            except Exception:
                logger.debug("_refresh_window_list: suppressed exception", exc_info=True)

        # 检查是否有变化（标题/颜色/所在屏幕——窗口跨屏挪动也要重建，
        # 因为钉死的内嵌面板只显示本屏窗口）
        try:
            current_info = _window_list_info(windows, self._compact_mode)
        except Exception:
            # 窗口在遍历过程中被删除，重新刷新
            self._last_window_info = None
            return
        self._sync_maximize_button(windows)
        if current_info == self._last_window_info:
            return  # 没有变化，跳过更新

        if self._update_changed_labels(windows, current_info):
            return

        # 更新缓存
        self._last_window_info = current_info
        self._cached_windows = windows

        # 记录当前选中（活动）窗口的 id，重建后据此恢复高亮，
        # 否则像切换 Compact 这类强制刷新会把高亮重置到第一项
        scroll = self.window_list.verticalScrollBar()
        scroll_position = scroll.value()
        prev_item = self.window_list.currentItem()
        prev_id = prev_item.data(Qt.ItemDataRole.UserRole) if prev_item else None

        # 阻止信号以避免不必要的 UI 更新
        self.window_list.blockSignals(True)

        # 更新列表
        self._items_by_window.clear()
        self._hovered_item = None
        self._polled_hover = False
        self.window_list.clear()
        # 钉死的内嵌面板只显示与宿主同屏的窗口：分散在不同显示器时，各屏的
        # 列表只关心本屏的工作区（跨屏跳转用浮动导航面板）。编号仍按全局
        # 顺序生成，同一窗口在每块屏上的序号一致。
        pinned = self._pinned_window()
        pin_key = _window_screen_key(pinned) if pinned is not None else None
        # 重建 id → weakref 映射；旧的失效项会自然淘汰
        import weakref as _weakref
        new_refs: dict = {}
        for window in windows:
            try:
                if sip.isdeleted(window):
                    continue
                if (pinned is not None and window is not pinned
                        and _window_screen_key(window) != pin_key):
                    continue
                color = self._item_text_color(window.get_window_color())
                item = QListWidgetItem()
                wid = id(window)
                # 只把 id（Python int）塞进 UserRole；真正的对象通过 weakref 解
                item.setData(Qt.ItemDataRole.UserRole, wid)
                item.setData(NAV_ATTENTION_ROLE, NAV_PRIORITY.get(window._nav_kind, 0))
                item.setData(NAV_OUTPUT_ROLE, window.has_nav_output)
                item.setData(_NAV_PULSE_ROLE, hash(window._workspace_id) & 0xffffffff)
                new_refs[wid] = _weakref.ref(window)
                item.setForeground(QColor(color))
                self.window_list.addItem(item)
                self._items_by_window[wid] = item
            except Exception:
                continue  # 窗口在处理过程中被删除/不稳定，跳过
        self._window_refs = new_refs
        self._sync_row_labels(windows)

        self.window_list.blockSignals(False)

        # Keep an explicit selection across refreshes. If it disappeared,
        # let the filter pick the best match instead of pinning the first row.
        query = self.search_input.text()
        if pinned is not None and not query.strip():
            prev_id = id(pinned)
        previous = self._items_by_window.get(prev_id)
        if previous is not None:
            self.window_list.setCurrentItem(previous)
        elif not query.strip() and self.window_list.count():
            self.window_list.setCurrentRow(0)

        self._filter_window_list(query, preserve=True)
        if scroll_position and not self.search_input.text().strip():
            # Restoring the selection can scroll an off-screen row into view.
            # Recompute the range after filtering before restoring the viewport.
            self.window_list.doItemsLayout()
            scroll.setValue(scroll_position)
        if self._embedded:
            self.window_menu_button.sync_marker()
            self.window_list_rebuilt.emit()
            self._measure_title_switcher()
        else:
            self._edge_tab.sync_markers()

    def _update_status_row(self):
        window = self.sender()
        wid = id(window)
        item = self._items_by_window.get(wid)
        if item is None:
            return
        item.setData(NAV_OUTPUT_ROLE, window.has_nav_output)
        item.setData(NAV_ATTENTION_ROLE, NAV_PRIORITY.get(window._nav_kind, 0))
        self.window_list.sync_pulse()
        if self._embedded:
            self.window_menu_button.sync_marker()
        else:
            self._edge_tab.sync_markers()

    # 淡化背景色缓存（类级别缓存）
    _faded_bg_cache = {}

    def _get_faded_bg_color(self, color_hex: str, *, hover=False) -> QColor:
        """生成淡化的背景色（与列表背景混合）- 带缓存

        Args:
            color_hex: 颜色的十六进制字符串，如 '#667eea'

        Returns:
            淡化后的 QColor 对象
        """
        list_bg = self._theme['bg_medium']  # 列表背景色（跟随主题）
        cache_key = (color_hex, list_bg, hover, bool(self._theme.get("is_light_theme")))
        if cache_key in self._faded_bg_cache:
            return self._faded_bg_cache[cache_key]

        theme_color = QColor(color_hex)
        bg_color = QColor(list_bg)

        # 混合主题色和背景色：深色主题约 40:60（够明显）；浅色主题只上
        # 一层淡淡的色（18%），压暗后的文字色配饱和底会像一块彩色补丁
        k = 0.18 if self._theme.get('is_light_theme') else 0.4
        # Press changes currentItem immediately, before we know whether the
        # gesture is a click or a drag. Make that feedback distinct from hover.
        if hover:
            k *= 0.5
        r = int(theme_color.red() * k + bg_color.red() * (1 - k))
        g = int(theme_color.green() * k + bg_color.green() * (1 - k))
        b = int(theme_color.blue() * k + bg_color.blue() * (1 - k))

        result = QColor(r, g, b)
        # 缓存结果（限制缓存大小）
        if len(self._faded_bg_cache) < 50:
            self._faded_bg_cache[cache_key] = result
        return result

    def _item_text_color(self, window_color: str) -> str:
        """列表项文字色：窗口色在浅色主题下压暗到可读（深色主题原样）。"""
        if self._theme.get('is_light_theme'):
            return readable_on_light(window_color)
        return window_color

    def _on_current_item_changed(self, current, previous):
        """选中项变化时更新颜色"""
        self._update_item_color(previous)
        self._update_item_color(current)

    def _cancel_search_activation(self):
        pending = self._pending_search
        if pending is None:
            return
        self._pending_search = None
        # Editing the query also cancels a delayed Dock restore. Never cancel
        # a more recent request from another window or keyboard shortcut.
        app = QApplication.instance()
        if pending.request is not None and getattr(app, '_navigator_activation_request', None) is pending.request:
            app._navigator_activation_request = None
            self._focus_switch_generation += 1

    def _on_item_clicked(self, item):
        """单击切换窗口"""
        # currentItemChanged already refreshed the pressed row.
        window = self._resolve_window(item)
        if window is None or item.isHidden():
            return
        if not self.search_active and (self._embedded or not self.search_input.text()):
            self._switch_to_window(window)
            return
        if self._pending_search is not None and self._pending_search.target() is window:
            return

        # Set this before switching: activation can synchronously move focus.
        pending = _SearchActivation(weakref.ref(window), time.monotonic() + 3.2)
        self._pending_search = pending
        self._switch_to_window(window)
        self._finish_search_after_activation(pending)

    def _finish_search_after_activation(self, pending):
        # Dock restores are asynchronous. Never raise the target again here.
        nav_ref = weakref.ref(self)
        app = QApplication.instance()
        pending.request = getattr(app, '_navigator_activation_request', None)

        def check():
            nav, target = nav_ref(), pending.target()
            if nav is None or sip.isdeleted(nav) or nav._pending_search is not pending:
                return
            if (target is None or sip.isdeleted(target)
                    or getattr(app, '_navigator_activation_request', None) is not pending.request):
                nav._pending_search = None
                return
            if (app.activeWindow() is target and app.focusWindow() is target.windowHandle()
                    and target.isVisible() and not target.isMinimized()):
                nav._pending_search = None
                if nav.search_active:
                    nav._finish_shortcut_search()
                else:
                    nav.search_input.clear()
                nav.select_window(target)
            elif time.monotonic() < pending.deadline:
                QTimer.singleShot(40, check)
            else:
                nav._cancel_search_activation()

        QTimer.singleShot(0, check)

    def _begin_keyboard_navigation(self):
        # Filtering and scrolling can emit itemEntered under a stationary pointer.
        self._keyboard_pointer = QCursor.pos()
        self.window_list.itemDelegate().clear_clipped_tooltip()
        self._set_hovered_item(None)

    def _on_item_entered(self, item):
        if self._keyboard_pointer is None:
            self._set_hovered_item(item)

    def _set_hovered_item(self, item, *, polled=False):
        # Activation alone doesn't guarantee a viewport enter/leave pair.
        # Keep tracking a polled row until Qt takes over or the pointer exits.
        self._polled_hover = polled and item is not None
        if item is self._hovered_item:
            return
        previous = self._hovered_item
        self._hovered_item = item
        self._update_item_color(previous)
        self._update_item_color(item)

    def _queue_hover_refresh(self):
        if (self.window_list.viewport().underMouse()
                or self.window_list.itemDelegate()._tooltip_key is not None):
            self._hover_layout_timer.start(0)

    def _refresh_hover_tooltip(self):
        if self._keyboard_pointer is not None:
            return
        viewport = self.window_list.viewport()
        position = QCursor.pos()
        local = viewport.mapFromGlobal(position)
        if (QApplication.widgetAt(position) is viewport and not self.window_list.is_dragging()
                and viewport.visibleRegion().contains(local)):
            self.window_list.itemDelegate().show_clipped_tooltip(
                self.window_list, self.window_list.itemAt(local))
        else:
            self.window_list.itemDelegate().clear_clipped_tooltip()

    def eventFilter(self, obj, event):
        """事件过滤器，处理鼠标离开列表

        注意：eventFilter 由 Qt 从 C++ 侧直接调用，一旦抛出未捕获异常，
        PyQt6 会调用 qFatal() abort 整个进程（闪退）。所以这里整体兜底，
        颜色刷新失败绝不能让事件过滤器抛出异常。
        """
        try:
            if (self._show_maximize_button
                    and event.type() in (QEvent.Type.WindowStateChange, QEvent.Type.Show,
                                         QEvent.Type.Hide, QEvent.Type.Close)
                    and isinstance(obj, main_window.MainWindow)):
                # Read the final QWidget state after the current window event.
                self._maximize_button_timer.start(0)
            if event.type() == QEvent.Type.UngrabMouse:
                if obj is self._resize_border and obj._resize_drag is not None:
                    obj._resize_drag = None
                    self._sync_floating_visibility(QApplication.applicationState())
                elif isinstance(obj, _NavigatorMoveTitle) and obj._drag_offset is not None:
                    obj._drag_offset = None
                    self._sync_floating_visibility(QApplication.applicationState())
            if obj is self.search_input:
                if event.type() == QEvent.Type.InputMethod:
                    self._search_composing = bool(event.preeditString())
                    if self._search_composing:
                        self._cancel_search_activation()
                elif event.type() in (QEvent.Type.FocusOut, QEvent.Type.Hide):
                    self._search_composing = False
                    if self.search_active and event.type() == QEvent.Type.FocusOut:
                        # Let a click inside the list reach its target before restoring.
                        QTimer.singleShot(0, self._check_search_focus)
                elif self._search_composing and event.type() == QEvent.Type.ShortcutOverride:
                    # Reserve candidate selection keys for the input method and line edit.
                    event.accept()
                    return True
                elif self._search_composing and event.type() == QEvent.Type.KeyPress:
                    return False
                elif self._passive_clicks and event.type() == QEvent.Type.MouseButtonPress:
                    self._activate_search(Qt.FocusReason.MouseFocusReason)
            if (not self._embedded and obj is self.search_input
                    and event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress)):
                sequence = QKeySequence(event.keyCombination())
                action = next((action for action in self._search_shortcut_actions
                               if not sip.isdeleted(action) and action.isEnabled()
                               and action.shortcut() == sequence), None)
                if action is not None:
                    # Run navigator actions from KeyPress so the search box
                    # finishes its shortcut override before focus moves.
                    event.accept()
                    if event.type() == QEvent.Type.KeyPress and not event.isAutoRepeat():
                        action.trigger()
                    return True
            if (obj is self.search_input and event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress)
                    and self._search_key(event)):
                return True
            if obj is self._toolbar_viewport and event.type() == QEvent.Type.Resize:
                self._fit_title_switcher_width()
            if obj == self.window_list.viewport():
                if event.type() == QEvent.Type.Enter and self._edge_tab is not None:
                    self._edge_tab._cocoa_list_visit = self._edge_tab._remove_title_monitor is not None
                if event.type() == QEvent.Type.MouseMove and not event.buttons():
                    if self._keyboard_pointer == event.globalPosition().toPoint():
                        return False
                    self._keyboard_pointer = None
                    item = self.window_list.itemAt(event.position().toPoint())
                    if item is not self._hovered_item or self._polled_hover:
                        self.window_list.itemDelegate().show_clipped_tooltip(
                            self.window_list, item)
                        self._set_hovered_item(item)
                elif event.type() == QEvent.Type.ToolTip:
                    if self._keyboard_pointer is not None:
                        return True
                    self.window_list.itemDelegate().show_clipped_tooltip(
                        self.window_list, self.window_list.itemAt(event.pos()), show_full=True)
                    return True
                elif event.type() == QEvent.Type.MouseButtonPress:
                    self._keyboard_pointer = None
                    self.window_list.itemDelegate().clear_clipped_tooltip()
                elif event.type() == QEvent.Type.Paint:
                    # The parent splitter can clip a fixed-size viewport without resizing it.
                    visible = obj.visibleRegion().boundingRect()
                    if visible != self._hover_visible_rect:
                        self._hover_visible_rect = visible
                        self._queue_hover_refresh()
                elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
                    self.window_list.itemDelegate().clear_clipped_tooltip()
                    if event.type() == QEvent.Type.Hide:
                        self._keyboard_pointer = None
                    self._set_hovered_item(None)
        except Exception:
            logger.debug("eventFilter: suppressed exception", exc_info=True)
        return super().eventFilter(obj, event)

    def _update_all_item_colors(self):
        for row in range(self.window_list.count()):
            self._update_item_color(self.window_list.item(row))

    def _update_item_color(self, item):
        if item is None or sip.isdeleted(item):
            return
        try:
            window = self._resolve_window(item)
            if window is None:
                return
            color = self._item_text_color(window.get_window_color())
            if item.foreground().color() != QColor(color):
                item.setForeground(QColor(color))
            selected = item is self.window_list.currentItem()
            if selected or item is self._hovered_item:
                background = QBrush(self._get_faded_bg_color(color, hover=not selected))
                if item.background() != background:
                    item.setBackground(background)
            elif item.background().style() != Qt.BrushStyle.NoBrush:
                item.setBackground(QBrush(Qt.BrushStyle.NoBrush))
        except Exception:
            # A window can be destroyed while Qt dispatches a selection change.
            logger.debug("Navigator row color refresh failed", exc_info=True)

    def _show_window_context_menu(self, pos):
        """窗口列表右键菜单：提供强制关闭等操作"""
        item = self.window_list.itemAt(pos)
        if item is None:
            return
        window = self._resolve_window(item)
        if window is None:
            return
        self._exec_window_context_menu(window, item.text(), self.window_list.viewport().mapToGlobal(pos))

    def _exec_window_context_menu(self, window, displayed_name, global_pos, *, switch_menu=None):
        if not hasattr(window, 'force_close_with_save'):
            return  # 非 MainWindow 类型，不支持

        th = self._theme
        menu = QMenu(switch_menu or self)
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {th['bg_light']};
                color: {th['text']};
                border: 1px solid {th['border']};
                border-radius: 4px;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 6px 20px;
                border-radius: 3px;
            }}
            QMenu::item:selected {{
                background-color: {th['accent']};
                color: #ffffff;
            }}
            QMenu::item:disabled {{
                color: {th['text_dim']};
            }}
        """)

        # 「移到显示器 ▸」：列出所有屏幕，窗口当前所在的那块置灰
        move_menu = menu.addMenu(t("window.move_to_display"))
        move_menu.setStyleSheet(menu.styleSheet())
        screens = QApplication.screens()
        try:
            cur = window.screen()
        except Exception:
            cur = None
        for scr in screens:
            label = scr.name() or "?"
            if scr is cur:
                label = t("window.move_to_display_current", name=label)
            act = move_menu.addAction(label)
            act.setEnabled(scr is not cur)
            act.triggered.connect(
                lambda _=False, w=window, sc=scr: self._move_window_to_screen(w, sc))
        if len(screens) < 2:
            move_menu.setEnabled(False)
            move_menu.setToolTip(t("window.move_to_display_single"))
        menu.addSeparator()

        folder = self._folder_key(window)
        rename = menu.addAction(t("window.folder_alias"))
        rename.setEnabled(bool(folder))
        marker = menu.addAction(t("window.output_marker"))
        marker.setCheckable(True)
        marker.setChecked(window.window_output_marker_enabled)
        menu.addSeparator()
        force_close_action = menu.addAction(t("window.force_close"))
        force_close_action.setToolTip(t("window.force_close_tooltip"))

        if switch_menu is not None:
            area = switch_menu.screen().availableGeometry()
            width = menu.sizeHint().width()
            if global_pos.x() + width > area.right() + 1:
                global_pos.setX(max(area.left(), switch_menu.frameGeometry().left() - width))
        chosen = menu.exec(global_pos)
        if sip.isdeleted(menu):
            return
        hover = _WindowSwitchHover.current
        if switch_menu is not None and hover and hover.menu is switch_menu:
            hover.context_return_rect = menu.frameGeometry()
        menu.deleteLater()
        if sip.isdeleted(window):
            return
        if chosen is rename:
            self._edit_folder_alias(folder)
        elif chosen is marker:
            window.set_window_output_marker_enabled(marker.isChecked())
            window._checkpoint_workspace()
        elif chosen is force_close_action:
            self._force_close_window(window, displayed_name)

    @staticmethod
    def _folder_key(window):
        cwd = getattr(window, '_window_cwd', None)
        return os.path.normcase(os.path.abspath(cwd)) if cwd else ''

    def _edit_folder_alias(self, folder):
        name, ok = QInputDialog.getText(
            self, t("window.folder_alias"), t("window.folder_alias_prompt", folder=folder),
            text=self._folder_aliases.get(folder, ''))
        if not ok or sip.isdeleted(self):
            return
        alias = name.strip()
        updated = {}

        def save(config):
            current = config.get('navigator_folder_aliases', {})
            if isinstance(current, dict):
                updated.update(current)
            if alias:
                updated[folder] = alias
            else:
                updated.pop(folder, None)
            config['navigator_folder_aliases'] = updated

        if not app_config.update_config_with(save, description='navigator-folder-alias'):
            QMessageBox.warning(self, t('msg.save_failed'), t('status.config_save_failed'))
            return
        for nav in {self, *main_window.MainWindow._iter_navigators()}:
            nav._folder_aliases = updated
            nav._force_refresh()

    def _on_quick_close_changed(self, enabled: bool):
        """保存 Quick Close，并让已打开的导航面板使用同一设置。"""
        self._quick_close = enabled
        self._save_navigator_config()
        for nav in main_window.MainWindow._iter_navigators():
            nav._quick_close = enabled

    def _force_close_window(self, window, title):
        """对一个窗口执行强制关闭（自动保存）。
        - 未勾选 Quick Close：弹窗确认后再执行
        - 勾选了 Quick Close：直接执行，不弹窗

        关闭动作通过 QTimer.singleShot(80, ...) 推迟执行 —— 否则在 Quick Close
        路径下我们仍处于右键菜单 exec() 的调用栈内，同步触发窗口销毁链
        （terminal.cleanup() 会 deleteLater 大量子 widget）会在 macOS Qt 上
        发生重入崩溃（菜单尚未完全清理 → 子 widget 提前销毁 → 段错误）。

        早先用过 singleShot(0)，但 macOS 上 native menu 的 NSPopupMenu 清理
        会跨越多个 runloop 迭代，0ms 仍可能与菜单清理重叠 → 段错误。
        80ms 足够让 NSApp 完成菜单 dismiss + widget deferred deletion 后再启动
        关窗流程；force_close_with_save 内部还会再做一次 hide + 异步真关闭，
        把 macOS NSWindow detach 与 Qt widget cleanup 隔离开。
        """
        if not window or sip.isdeleted(window):
            return

        if not self._quick_close:
            # 父窗口（导航面板）有 QWidget 全局 QSS，会级联进 QMessageBox 把
            # 文字染得看不清。这里：
            # 1. 不传 parent，避免 QSS 级联
            # 2. 自己组合一套跟随当前主题的 QSS，与导航面板风格一致
            th = self._theme
            msg_box = QMessageBox()
            msg_box.setWindowTitle(t("window.force_close_confirm_title"))
            from task_guard import show_details, task_lines, task_message
            lines = task_lines(term for group in getattr(window, "tab_terminals", {}).values()
                               for term in group)
            message = t("window.force_close_confirm_msg", title=title)
            show_details(msg_box, lines, th)
            msg_box.setText(task_message(lines, message))
            msg_box.setIcon(QMessageBox.Icon.Warning)
            msg_box.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            msg_box.action(t("msg.close_window"), danger=True)
            msg_box.setDefaultButton(QMessageBox.StandardButton.No)
            from main_window_theme import message_box_qss
            msg_box.setStyleSheet(message_box_qss(th))
            # 让弹窗显示在导航面板附近
            geo = self.geometry()
            msg_box.move(geo.x() + max(0, (geo.width() - 360) // 2),
                         geo.y() + max(0, (geo.height() - 180) // 2))
            if msg_box.exec() != QMessageBox.StandardButton.Yes:
                return

        # 推迟一拍：等当前事件处理（包括右键菜单的 exec）完全退栈再真正关窗
        # 用 weakref 持有 navigator，避免 do_close 持有强引用导致刷新逻辑
        # 在 navigator 已被销毁时仍试图访问
        import weakref
        nav_ref = weakref.ref(self)

        def do_close():
            try:
                if window and not sip.isdeleted(window):
                    window.force_close_with_save()
            except RuntimeError:
                # 窗口已被销毁
                pass
            except Exception as e:
                logger.warning(f"[ForceClose] do_close failed: {e}")
            # 关闭完成后再刷新列表（navigator 仍存活时）
            def safe_refresh():
                nav = nav_ref()
                if nav is not None and not sip.isdeleted(nav):
                    try:
                        nav._refresh_window_list()
                    except Exception:
                        # 由 QTimer 回调，异常绝不能逃逸（否则 PyQt6 abort 闪退）
                        logger.debug("safe_refresh: suppressed exception", exc_info=True)
            QTimer.singleShot(200, safe_refresh)

        # 80ms 足以让 macOS native menu 完成 dismiss 与 popup widget 的
        # deferred deletion 后再启动关窗。0ms 在 macOS 上仍可能与菜单清理重叠。
        QTimer.singleShot(80, do_close)

    @staticmethod
    def _activate_window(window):
        app = QApplication.instance()
        request = object()
        app._navigator_activation_request = request
        if QApplication.platformName() == 'cocoa':
            native = window._native_ns_window()
            if window.isMinimized() or (native is not None and native.isMiniaturized()):
                WindowNavigatorPanel._activate_after_dock_restore(app, window, request)
                return
        if window.isMinimized():
            window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
        if app.focusWindow() is not window.windowHandle() or app.activeWindow() is not window:
            window.raise_()
            window.activateWindow()

    @staticmethod
    def _floating_search_key_origin():
        # AppKit can dispatch a menu shortcut before Qt activates the
        # floating panel. The native event still identifies its recipient.
        panel = main_window.MainWindow._global_window_navigator
        if (panel is None or sip.isdeleted(panel) or not panel.isVisible()
                or panel.focusWidget() is not panel.search_input):
            return None
        try:
            import objc
            from AppKit import NSApp, NSEventTypeKeyDown
            event = NSApp.currentEvent()
            if event is not None and event.type() == NSEventTypeKeyDown:
                native = objc.objc_object(c_void_p=int(panel.winId())).window()
                if native is not None and event.windowNumber() == native.windowNumber():
                    return panel
        except (ImportError, AttributeError, RuntimeError):
            logger.debug("Cannot identify shortcut window", exc_info=True)
        return None

    @staticmethod
    def _activate_after_dock_restore(app, window, request):
        source = app.activeWindow()
        search_origin = WindowNavigatorPanel._floating_search_key_origin()
        viewed = source._viewed_window() if isinstance(source, WindowNavigatorPanel) else source

        def request_is_current():
            active = app.activeWindow()
            # A still-active minimized window can hand focus back to another
            # terminal while the Dock animation is in progress.
            source_matches = active in (None, source, viewed, window, search_origin) or (
                source is window and isinstance(active, main_window.MainWindow))
            return (app._navigator_activation_request is request and source_matches
                    and app.applicationState() == Qt.ApplicationState.ApplicationActive
                    and app.activeModalWidget() is None)

        def activate(window_restored):
            if not window_restored:
                return
            deadline = time.monotonic() + 0.4

            def focus_restored_window():
                if (not request_is_current() or sip.isdeleted(window)
                        or not window.isVisible() or window.isMinimized()):
                    return
                native = window._native_ns_window()
                if native is not None and (native.isMiniaturized() or not native.isVisible()):
                    return
                if app.activeWindow() is not window or app.focusWindow() is not window.windowHandle():
                    window.raise_()
                    window.activateWindow()
                    if time.monotonic() < deadline:
                        QTimer.singleShot(40, focus_restored_window)

            focus_restored_window()

        _restore_from_dock(window, request_is_current, activate)

    def _viewed_window(self):
        ref = self._window_refs.get(self.window_list.viewed_window_id)
        window = ref() if ref is not None else None
        if window is not None and not sip.isdeleted(window):
            return window
        return None

    @staticmethod
    def _focus_window_terminal(window):
        """导航是明确的输入目标切换：优先恢复目标窗口当前页的活跃终端。"""
        if sip.isdeleted(window) or not window.isEnabled():
            return
        if QApplication.activeModalWidget() is not None:
            return
        terminal = getattr(window, 'terminal', None)
        if terminal is not None and not sip.isdeleted(terminal) and terminal.isVisible():
            terminal.setFocus(Qt.FocusReason.OtherFocusReason)

    def _listed_windows(self):
        # A text filter hides rows but does not dismiss their tasks.
        for row in range(self.window_list.count()):
            item = self.window_list.item(row)
            ref = self._window_refs.get(item.data(Qt.ItemDataRole.UserRole))
            window = ref() if ref else None
            if window is None or sip.isdeleted(window) or window._closing_in_progress:
                continue
            yield item, window

    def _pending_tasks(self):
        # Tie-break in navigator order, then in notification arrival order.
        for _, window in self._listed_windows():
            for terminal, kind in list(window._nav_attention_terms.items()):
                if window._can_receive_terminal_alert(terminal):
                    yield kind, window, terminal
            if window._nav_nonterminal_attention:
                yield "done", window, None

    def _jump_to_task(self):
        if QApplication.activeModalWidget() or QApplication.activePopupWidget():
            return
        task = max(self._pending_tasks(), key=lambda t: NAV_PRIORITY[t[0]], default=None)
        if task is None:
            self._refresh_window_list()
            return
        _, window, terminal = task
        if terminal is None:
            self._switch_to_window(window)
            window._acknowledge_window_notice()
            return
        index = window._find_tab_of_terminal(terminal)
        if index is None:
            return
        window._nav_jump_terminal = terminal
        try:
            window._hide_git_diff()
            window.tab_widget.setCurrentIndex(index)
            window.active_terminal = terminal
            terminal.setFocus(Qt.FocusReason.OtherFocusReason)
            self._switch_to_window(window)
            if window.isActiveWindow() and terminal.hasFocus():
                window._acknowledge_terminal(terminal)
        finally:
            window._nav_jump_terminal = None

    def _switch_to_window(self, window):
        """切换窗口并交还终端输入焦点，覆盖鼠标事件末尾的列表焦点恢复。"""
        self._focus_switch_generation = getattr(self, '_focus_switch_generation', 0) + 1
        generation = self._focus_switch_generation
        if window is not None and not sip.isdeleted(window):
            try:
                nav = getattr(window, 'nav_panel', None)
                if nav is not None and nav.window_menu_button.isVisible():
                    # Raising an overlapping window can issue an enter with a
                    # stationary pointer. Keep keyboard input in its terminal.
                    nav.window_menu_button.block_hover_under_cursor()
                self._activate_window(window)
                self.window_switch_requested.emit(window)
                self._focus_window_terminal(window)
                nav_ref, window_ref = weakref.ref(self), weakref.ref(window)

                def finish_focus_switch():
                    nav, target = nav_ref(), window_ref()
                    if (nav is None or sip.isdeleted(nav)
                            or generation != nav._focus_switch_generation
                            or target is None or sip.isdeleted(target)):
                        return
                    # 不重新激活窗口：用户若已切到别处，过期回调不能抢走焦点。
                    if target.isActiveWindow():
                        nav._focus_window_terminal(target)

                QTimer.singleShot(0, finish_focus_switch)
            except RuntimeError:
                self._refresh_window_list()
        # 钉死模式的列表高亮仍指向宿主，但键盘焦点交给被点击的终端。
        if self._pinned_window() is not None and self._pending_search is None:
            self.select_window(None)

    def showEvent(self, event):
        """显示时刷新列表"""
        super().showEvent(event)
        # Hovering the edge repeatedly should preserve the list's scroll position.
        self._refresh_window_list()
        if self._edge_tab:
            self._edge_tab.start_title_press_monitor()
            self._edge_tab.arm()

    def hideEvent(self, event):
        """隐藏时保存设置"""
        if self._edge_tab:
            if self._resize_border is not None:
                self._resize_border._resize_drag = None
            if isinstance(getattr(self, 'title_label', None), _NavigatorMoveTitle):
                self.title_label._drag_offset = None
            self._edge_tab.stop_title_press_monitor()
            self._edge_tab._cocoa_list_visit = False
            self._edge_tab.timer.stop()
            self._edge_tab.finish_title_drag()
        if not self._show_on_activate and (not self._edge_tab or self._edge_tab.docked_screen is None):
            self._save_navigator_config()
        super().hideEvent(event)

    def _save_navigator_config(self):
        """保存导航面板设置到主配置文件（app_config 单点：锁 + 原子写 + 失败日志）"""
        try:
            patch = {
                'navigator_sort_mode': self._sort_mode,
                'navigator_manual_order': list(self._persisted_order),
                'navigator_font_size': self._font_size,
                'navigator_quick_close': bool(self._quick_close),
                'navigator_compact': bool(self._compact_mode),
            }
            # 内嵌模式下 self.x()/y() 是控件在父布局里的坐标，没有意义，不写几何
            if not self._embedded:
                position = self.pos()
                if QApplication.platformName().startswith('wayland') and self.screen():
                    # Wayland does not expose global top-level window positions.
                    position = self.screen().availableGeometry().topLeft()
                patch['navigator_dock_edge'] = self._edge_tab.last_docked_edge
                patch.update(self._edge_tab.display_config())
                patch['navigator_side_handle'] = self._edge_tab.side_handle
                patch['navigator_geometry'] = [position.x(), position.y(), self.width(), self.height()]
            app_config.update_config(patch, description='navigator')
        except Exception:
            logger.debug("_save_navigator_config: suppressed exception", exc_info=True)

    def _load_navigator_config(self):
        """从主配置文件加载导航面板设置"""
        try:
            config = app_config.read_config()
            if config:
                self._show_maximize_button = config.get('navigator_show_maximize_button') is True
                self._sync_maximize_button()
                if self._edge_tab:
                    self._edge_tab.auto_hide = config.get('navigator_edge_auto_hide', True) is True
                aliases = config.get('navigator_folder_aliases', {})
                if isinstance(aliases, dict):
                    self._folder_aliases = aliases
                mode = config.get('navigator_sort_mode', 'time')
                self._sort_mode = mode if mode in ('time', 'name', 'manual') else 'time'
                order = config.get('navigator_manual_order', [])
                self._persisted_order = [key for key in order if isinstance(key, str)] if isinstance(order, list) else []
                self.window_list.show_drag_hint(self._sort_mode == 'manual')
                size = config.get('navigator_list_font_pt')
                self._list_font_pt = size if type(size) is int and size in _WindowSwitchMenu.FONT_SIZES else 0
                font_size = config.get('navigator_font_size', 12)
                if type(font_size) is int and 8 <= font_size <= 24:
                    self._font_size = font_size
                self._apply_list_font_size()
                # 恢复 Quick Close 偏好
                self._quick_close = bool(config.get('navigator_quick_close', False))
                self._compact_mode = bool(config.get('navigator_compact', True))
                # 恢复窗口位置和大小（仅浮动模式）
                geo = config.get('navigator_geometry')
                if not self._embedded:
                    self._edge_tab._saved_display = config.get('navigator_stowed_display')
                    positions = config.get('navigator_display_positions')
                    if isinstance(positions, dict):
                        self._edge_tab._screen_positions = dict(positions)
                    self._restore_floating_geometry(geo)
                    handle = config.get('navigator_side_handle')
                    if (isinstance(handle, (list, tuple)) and len(handle) == 2
                            and handle[0] in ('left', 'right') and type(handle[1]) is int and handle[1] >= 0):
                        self._edge_tab.side_handle = tuple(handle)
                        self._edge_tab.last_docked_edge = handle[0]
                    edge = config.get('navigator_dock_edge')
                    if edge in ('top', 'bottom', 'left', 'right'):
                        self._edge_tab.last_docked_edge = edge
        except Exception:
            logger.debug("_load_navigator_config: suppressed exception", exc_info=True)

    def _restore_floating_geometry(self, geometry):
        if (not isinstance(geometry, list) or len(geometry) != 4
                or any(type(value) is not int for value in geometry)):
            return
        x, y, width, height = geometry
        if width <= 0 or height <= 0:
            return
        overlaps_screen = False
        for screen in QApplication.screens():
            area = _navigator_work_area(screen)
            bounds = screen.geometry()
            # A visible body is insufficient when the top of the panel is inaccessible.
            # Native decorations can extend beyond the work area while on screen.
            if not (bounds.left() <= x <= area.right() - 39
                    and bounds.top() <= y <= area.bottom() - 39):
                overlaps_screen |= (x <= area.right() and x + width > area.left()
                                    and y <= area.bottom() and y + height > area.top())
                continue
            self.resize(min(width, area.width()), min(height, area.height()))
            if not QApplication.platformName().startswith('wayland'):
                self.move(max(area.left(), min(x, area.right() + 1 - self.width())),
                          max(area.top(), min(y, area.bottom() + 1 - self.height())))
            return
        # A disconnected display can leave a valid size with no usable position.
        screen = QApplication.primaryScreen()
        if not overlaps_screen and screen is not None:
            area = _navigator_work_area(screen)
            self.resize(min(width, area.width()), min(height, area.height()))

    def closeEvent(self, event):
        """关闭时保存设置、停止定时器并发送关闭信号"""
        self._save_navigator_config()
        if self._edge_tab:
            self._edge_tab.dismiss()
        self._show_on_activate = False
        self._refresh_timer.stop()
        self.panel_closed.emit()
        super().closeEvent(event)

    def _pinned_window(self):
        """高亮钉死的窗口（内嵌面板的宿主）；未钉死或已销毁时返回 None。"""
        if self._pinned_ref is None:
            return None
        w = self._pinned_ref()
        if w is None or sip.isdeleted(w):
            return None
        return w

    def select_window(self, window):
        """选中指定的窗口项

        当某个窗口被激活时调用此方法，更新列表的选中状态。
        钉死模式下忽略传入目标，永远高亮宿主窗口自己——在 A 窗口的列表里
        高亮别的窗口没有意义，高亮应标识「本列表属于谁」。
        """
        pinned = self._pinned_window()
        if pinned is not None:
            window = pinned
        target_id = id(window) if window is not None else None
        if target_id is None:
            return
        if not self._embedded:
            self._edge_tab._remember_companion(window)
            # Share the viewed window's actions so live rebinding also
            # applies while the floating navigator has keyboard focus.
            action = window.shortcut_actions['toggle_navigator']
            if action is not self._toggle_action:
                if self._toggle_action is not None and not sip.isdeleted(self._toggle_action):
                    self.removeAction(self._toggle_action)
                self.addAction(action)
                self._toggle_action = action
            self._search_shortcut_actions = tuple(
                window.shortcut_actions[key] for key in ('prev_window', 'next_window', 'recent_window', 'search_windows'))
            self.apply_gui_font_scale(window._current_gui_font_scale())
        if self.window_list.viewed_window_id != target_id:
            previous_id = self.window_list.viewed_window_id
            self.window_list.viewed_window_id = target_id
            if any(item is not None and item.data(NAV_OUTPUT_ROLE)
                   for item in (self._items_by_window.get(previous_id), self._items_by_window.get(target_id))):
                self.window_list.scheduleDelayedItemsLayout()
            self.window_list.sync_pulse()
            if self._embedded:
                self.window_menu_button.sync_marker()
                if self._folded_menu is not None:
                    self._folded_menu._sync_actions()
            else:
                self._edge_tab.sync_markers()
            self.window_list.viewport().update()
        # OS activation (including focus returning after a close) changes
        # the viewed marker, but must not replace the user's search result.
        # Clearing the query selects the viewed window in _filter_window_list.
        if self.search_input.text().strip():
            return
        item = self._items_by_window.get(target_id)
        previous = self.window_list.currentItem()
        if item is not None and item is not previous and not item.isHidden():
            with QSignalBlocker(self.window_list):
                self.window_list.setCurrentItem(item)
            self._on_current_item_changed(item, previous)


# main_window re-exports WindowNavigatorPanel, so define it before importing either way.
import main_window
