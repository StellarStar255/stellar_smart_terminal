"""「整组搬家」拖拽把手：抓住它一次拖动导航列表里的全部窗口。

场景：笔记本接上大显示器后，把一屏的终端窗口整体挪过去，不用逐个拖。
- 普通窗口随拖动平移；最大化窗口在松手时切换屏幕，保留还原几何；
- 松手时若光标落在另一块屏幕上，按「源屏可用区 → 目标屏可用区」等比
  重排每个窗口的位置与尺寸（小屏到大屏自动放大），最大化窗口在新屏重新最大化；
- 全屏窗口（macOS 独立 Space）搬不动，跳过。
- 拖动途中按 Esc 取消，所有窗口弹回原位；
不用把手时，窗口标题栏照常单独拖动，互不影响。
"""
from PyQt6 import sip
from PyQt6.QtCore import QPoint, QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QApplication, QWidget

from app_logging import get_logger

logger = get_logger(__name__)


def map_rect_between(rect: QRect, src: QRect, dst: QRect) -> QRect:
    """把 rect 按它在 src 里的相对位置/占比，等比映射到 dst，并收进 dst 内。"""
    if src.width() <= 0 or src.height() <= 0:
        return QRect(rect)
    sx = dst.width() / src.width()
    sy = dst.height() / src.height()
    w = max(1, min(dst.width(), round(rect.width() * sx)))
    h = max(1, min(dst.height(), round(rect.height() * sy)))
    x = dst.left() + round((rect.left() - src.left()) * sx)
    y = dst.top() + round((rect.top() - src.top()) * sy)
    x = max(dst.left(), min(x, dst.left() + dst.width() - w))
    y = max(dst.top(), min(y, dst.top() + dst.height() - h))
    return QRect(x, y, w, h)


def _screen_of(window):
    try:
        s = window.screen()
        if s is not None:
            return s
    except Exception:
        pass
    return QApplication.screenAt(window.frameGeometry().center())


def cancel_pending_placement(window):
    window._pending_move_geometry = None
    animation = getattr(window, '_slide_anim', None)
    if animation is not None and not sip.isdeleted(animation):
        animation.stop()


def place_on_screen(window, screen, geometry):
    """Move in client coordinates and reconcile a late native DPI change."""
    previous = window.devicePixelRatioF()
    ratio = previous / screen.devicePixelRatio()
    window.setScreen(screen)
    window.setGeometry(geometry)
    _schedule_placement_check(window, geometry, scale_changed=True, scale_ratio=ratio)


def _schedule_placement_check(window, geometry, *, scale_changed=False, scale_ratio=1):
    observed = window.geometry()
    if observed == geometry and not scale_changed:
        return
    window._pending_move_geometry = geometry

    def check():
        if sip.isdeleted(window) or window._pending_move_geometry is not geometry:
            return
        window._pending_move_geometry = None
        if not window.isVisible() or window.isMinimized() or window.isFullScreen() or window.isMaximized():
            return
        # A newer resize or move takes priority over retrying a failed placement.
        current = window.geometry()
        if current == geometry:
            return
        near_target = (current.topLeft() - geometry.topLeft()).manhattanLength() <= 2
        if scale_changed and near_target and current.size() in (
                geometry.size(), geometry.size() * scale_ratio):
            # A frame-margin change can shift a settled window by one logical
            # pixel on every round trip. Correct only that rounding error.
            window.setGeometry(geometry)
        elif current == observed:
            # Force a native resize when the window manager adjusted the placement.
            window.resize(geometry.width(), max(1, geometry.height() - 1))
            window.setGeometry(geometry)

    QTimer.singleShot(40 if scale_changed else 350, check)


class GroupMoveSession:
    """一次整组拖动：begin 快照各窗口原位，drag 刚性平移，finish 跨屏重排。"""

    def __init__(self, windows, start_global: QPoint):
        self.start = QPoint(start_global)
        self.items = []  # [(window, 原 pos, 原 geometry, 原屏幕, 是否最大化)]
        seen = set()
        for w in windows:
            if w is None or id(w) in seen:
                continue
            seen.add(id(w))
            try:
                if sip.isdeleted(w) or not w.isVisible():
                    continue
                if w.isFullScreen() or w.isMinimized():
                    continue
                cancel_pending_placement(w)
                maximized = w.isMaximized()
                geometry = w.normalGeometry() if maximized else w.geometry()
                self.items.append((w, w.pos(), geometry, _screen_of(w), maximized))
            except Exception:
                logger.debug("GroupMoveSession: skip window", exc_info=True)

    def _alive(self):
        for item in self.items:
            window, _, _, _, was_maximized = item
            if sip.isdeleted(window) or not window.isVisible():
                continue
            if window.isFullScreen() or window.isMinimized():
                continue
            if window.isMaximized() == was_maximized:
                yield item

    def drag_to(self, global_pos: QPoint):
        delta = global_pos - self.start
        for w, pos, geo, _scr, was_max in self._alive():
            if was_max:
                continue
            cancel_pending_placement(w)
            target = QApplication.screenAt(geo.center() + delta)
            if target is not None and (target.devicePixelRatio() != w.devicePixelRatioF()
                                       or w.size() != geo.size()):
                place_on_screen(w, target, geo.translated(delta))
            else:
                w.move(pos + delta)

    def cancel(self):
        """Esc 取消：所有窗口回到按下把手时的位置。"""
        for w, pos, geo, screen, was_max in self._alive():
            if was_max:
                continue
            try:
                cancel_pending_placement(w)
                if screen is not None and not sip.isdeleted(screen) and (
                        w.screen() is not screen or w.size() != geo.size()):
                    place_on_screen(w, screen, geo)
                else:
                    w.move(pos)
            except Exception:
                logger.debug("GroupMoveSession.cancel: suppressed", exc_info=True)

    def finish(self, global_pos: QPoint):
        """松手：光标落在别的屏幕上 → 等比重排到该屏；否则保持平移结果。"""
        target = QApplication.screenAt(global_pos)
        if target is not None:
            self.relayout_to(target)

    def relayout_to(self, target, anchor: QPoint = None):
        """把不在 target 上的窗口按原屏 → target 可用区等比重排。

        anchor：单窗口拖出列表时的松手点——窗口顶边中点对准它（仍收在屏内），
        让窗口落在鼠标放下的地方；不给则保持等比映射的相对位置。
        返回实际搬动的窗口数。
        """
        dst = target.availableGeometry()
        moved = 0
        for w, _pos, geo, src_screen, was_max in self._alive():
            if src_screen is None or src_screen is target:
                continue
            new_geo = map_rect_between(geo, src_screen.availableGeometry(), dst)
            if anchor is not None and not was_max:
                new_geo.moveTopLeft(QPoint(anchor.x() - new_geo.width() // 2,
                                           anchor.y() - 10))
                new_geo = map_rect_between(new_geo, dst, dst)  # 收回屏内
            try:
                # Qt converts setGeometry using the current screen's scale.
                # Switch first so a 2x -> 1x move cannot double the window.
                scale_changed = src_screen.devicePixelRatio() != target.devicePixelRatio()
                cancel_pending_placement(w)
                if was_max:
                    # 先回到普通状态落到新屏，再在新屏最大化
                    w.setScreen(target)
                    w.showNormal()
                    w.setGeometry(new_geo)
                    w.showMaximized()
                elif scale_changed:
                    place_on_screen(w, target, new_geo)
                else:
                    w.setGeometry(new_geo)
                    _schedule_placement_check(w, new_geo)
                moved += 1
            except Exception:
                logger.debug("GroupMoveSession.relayout_to: suppressed", exc_info=True)
        return moved


def move_windows_to_screen(windows, target, anchor: QPoint = None) -> int:
    """把窗口搬到 target 屏幕（等比缩放；给 anchor 时落在该点）。返回搬动数。"""
    return GroupMoveSession(windows, QPoint()).relayout_to(target, anchor)


def move_window_to_point(window, global_pos: QPoint) -> bool:
    """列表条目拖出后松手：窗口顶边中点落到松手点（收在该屏可用区内）。

    松手点在别的屏幕上 → 按两屏可用区等比缩放尺寸；同一块屏 → 尺寸不变只挪位置。
    最大化窗口先还原再落位。返回是否搬动了。
    """
    target = QApplication.screenAt(global_pos)
    if target is None:
        return False
    session = GroupMoveSession([window], QPoint())
    if not session.items:
        return False
    w, _pos, geo, src_screen, was_max = session.items[0]
    if src_screen is not None and src_screen is not target:
        return session.relayout_to(target, anchor=global_pos) > 0
    dst = target.availableGeometry()
    new_geo = QRect(geo)
    new_geo.moveTopLeft(QPoint(global_pos.x() - geo.width() // 2, global_pos.y() - 10))
    new_geo = map_rect_between(new_geo, dst, dst)  # 收回屏内
    try:
        if was_max:
            w.showNormal()
        w.setGeometry(new_geo)
    except Exception:
        logger.debug("move_window_to_point: suppressed", exc_info=True)
        return False
    _schedule_placement_check(w, new_geo)
    return True


class GroupMoveGrip(QWidget):
    """画成 2×3 圆点的拖拽把手（矢量绘制，避免字形在 macOS 被渲染成 emoji）。

    windows_provider: 无参回调，返回按下时要一起移动的窗口列表。
    """

    moved = pyqtSignal()  # 一次整组拖动结束

    def __init__(self, windows_provider, parent=None):
        super().__init__(parent)
        self._provider = windows_provider
        self._session = None
        self._color = QColor('#888888')
        self._hover_color = QColor('#667eea')
        self._hover = False
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setFixedSize(22, 20)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_colors(self, normal: str, hover: str):
        self._color = QColor(normal)
        self._hover_color = QColor(hover)
        self.update()

    def sizeHint(self):
        return QSize(22, 20)

    def enterEvent(self, event):
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        active = self._hover or self._session is not None
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._hover_color if active else self._color)
        r = 1.6
        cx0 = self.width() / 2 - 3
        cy0 = self.height() / 2 - 5
        for col in range(2):
            for row in range(3):
                p.drawEllipse(QPoint(round(cx0 + col * 6), round(cy0 + row * 5)).toPointF(), r, r)
        p.end()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        try:
            windows = list(self._provider() or [])
        except Exception:
            logger.debug("GroupMoveGrip: provider failed", exc_info=True)
            windows = []
        self._session = GroupMoveSession(windows, event.globalPosition().toPoint())
        # 拖动期间接管键盘，Esc 才能送到把手（焦点通常在终端上）
        self.grabKeyboard()
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self.update()
        event.accept()

    def mouseMoveEvent(self, event):
        if self._session is None:
            return super().mouseMoveEvent(event)
        self._session.drag_to(event.globalPosition().toPoint())
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._session is None or event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)
        session = self._end_session()
        # 把手本身随宿主窗口一起移动，光标位置一律用全局坐标
        session.finish(event.globalPosition().toPoint())
        self.moved.emit()
        event.accept()

    def keyPressEvent(self, event):
        if self._session is not None and event.key() == Qt.Key.Key_Escape:
            # 取消后左键仍按着：之后的移动/松手因 _session 为空一律忽略
            self._end_session().cancel()
            self.moved.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def _end_session(self):
        session, self._session = self._session, None
        self.releaseKeyboard()
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.update()
        return session
