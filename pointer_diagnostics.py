"""Diagnose lost pointer input without recording clicks or forcing window focus."""
import time

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QPoint, Qt, QTimer
from PyQt6.QtGui import QCursor, QKeySequence
from PyQt6.QtWidgets import (QApplication, QDialog, QLabel, QPushButton,
                             QVBoxLayout, QWidget)

from i18n import t
import pointer_native as native


def recover(owner):
    """Only clean up abandoned gestures. Never dismiss a prompt or submit input."""
    app = QApplication.instance()
    blocker = app.activeModalWidget() or app.activePopupWidget()
    if blocker is not None:
        if not blocker.isVisible() and blocker is app.activeModalWidget():
            blocker.show()
        if blocker.isVisible():
            if not any(screen.availableGeometry().intersects(blocker.frameGeometry())
                       for screen in app.screens()):
                blocker.move(owner.frameGeometry().center() - blocker.rect().center())
            blocker.raise_()
            blocker.activateWindow()
        return 'pointer.prompt'
    if app.mouseButtons() or app.activeWindow() is not owner:
        return 'pointer.busy'
    changed = False
    drag = getattr(app, '_active_layout_drag', None)
    if drag and drag['owner'] is owner:
        drag['cancel']()
        changed = True
    bar = owner.detachable_tab_bar
    if bar._drag_start_pos is not None:
        bar._reset_drag_state()
        changed = True
    for group in owner.tab_terminals.values():
        for term in group:
            if term._is_selecting:
                term._interrupt_selection_drag()
                changed = True
    grabber = QWidget.mouseGrabber()
    if grabber is not None and grabber.window() is owner:
        grabber.releaseMouse()
        changed = True
    if app.focusWidget() is None and owner.terminal is not None:
        owner.terminal.setFocus()
        changed = True
    return 'pointer.restored' if changed else 'pointer.ok'


def _points(owner):
    rect = owner.rect()
    cursor = QCursor.pos()
    points = [cursor] if rect.contains(owner.mapFromGlobal(cursor)) else []
    for x in (0.5, 0.2, 0.8):
        points.append(owner.mapToGlobal(QPoint(int(rect.width() * x), rect.center().y())))
    return points


def _inspect(owner):
    try:
        cover, point = native.probe(owner, _points(owner))
        return cover, point, 'pointer.cover' if cover else 'pointer.clear'
    except Exception:
        # Window managers may deny inspection or remove a window mid-query.
        return None, None, 'pointer.unavailable'


def show_check(owner):
    notice = owner.statusbar.findChild(QPushButton, 'pointerNotice')
    if notice:
        notice.hide()
        notice.deleteLater()
    existing = owner.findChild(QDialog, 'pointerCheck')
    if existing and existing.isVisible():
        existing.raise_()
        existing.activateWindow()
        return
    status = recover(owner)
    if status == 'pointer.prompt':
        owner.statusbar.showMessage(t(status), 8000)
        return
    cover, point, result = _inspect(owner)
    dialog = QDialog(owner, Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint)
    dialog.setObjectName('pointerCheck')
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.setWindowTitle(t('pointer.title'))
    layout = QVBoxLayout(dialog)
    text = [t(status), t(result, app=cover.name if cover else '')]
    if cover or result == 'pointer.unavailable':
        text.append(t('pointer.hint'))
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setText('\n\n'.join(text))
    layout.addWidget(label)
    close = QPushButton(t('common.close'))
    close.clicked.connect(dialog.reject)
    close.setDefault(True)
    layout.addWidget(close)

    def retry():
        dialog.close()
        QTimer.singleShot(100, owner._check_pointer)

    retry_button = QPushButton(t('notice.retry'))
    retry_button.clicked.connect(retry)
    layout.addWidget(retry_button)

    def hide():
        dialog.close()
        # Let the window manager remove the diagnostic surface before probing.
        QTimer.singleShot(180, apply_hide)

    def apply_hide():
        if sip.isdeleted(owner):
            return
        try:
            ok = native.hide_cover(owner, point, cover)
        except Exception:
            ok = False
        if ok:
            QTimer.singleShot(500, verify)
        else:
            owner.statusbar.showMessage(t('pointer.failed'), 8000)

    def verify():
        if sip.isdeleted(owner):
            return
        try:
            ok = native.hidden(cover)
        except Exception:
            ok = False
        owner.statusbar.showMessage(t('pointer.sent' if ok else 'pointer.failed'), 8000)

    if cover and cover.can_hide:
        key = 'pointer.hide' if QApplication.platformName() == 'cocoa' else 'pointer.minimize'
        button = QPushButton(t(key, app=cover.name.replace('&', '&&')))
        button.setAutoDefault(False)
        button.clicked.connect(hide)
        layout.addWidget(button)
    dialog.resize(440, dialog.sizeHint().height())
    dialog.show()
    dialog.activateWindow()
    close.setFocus()


class PointerMonitor(QObject):
    """A single process-wide observer. Only inspect windows after missed input."""
    def __init__(self, app, window_type):
        super().__init__(app)
        self.window_type = window_type
        self.last_count = None
        self.delivered = False
        self.pending = None
        self.quiet_until = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        if app.platformName() in ('cocoa', 'windows', 'xcb'):
            app.installEventFilter(self)
            app.applicationStateChanged.connect(self.state_changed)
            self.state_changed(app.applicationState())

    def state_changed(self, state):
        self.last_count = self.pending = None
        if state == Qt.ApplicationState.ApplicationActive:
            self.timer.start(500)
        else:
            self.timer.stop()

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            self.delivered = True
            self.pending = None
        return False

    def tick(self):
        app = QApplication.instance()
        owner = app.activeWindow()
        now = time.monotonic()
        if (not isinstance(owner, self.window_type) or not owner.isVisible() or owner.isMinimized()
                or app.activePopupWidget() or app.activeModalWidget() or QWidget.mouseGrabber()
                or getattr(app, '_active_layout_drag', None) or now < self.quiet_until):
            self.pending = self.last_count = None
            return
        try:
            previous, self.last_count = self.last_count, native.press_count()
            delivered, self.delivered = self.delivered, False
            if previous is None or delivered or self.last_count == previous or self.last_count is False:
                return
            point = QCursor.pos()
            if not owner.rect().contains(owner.mapFromGlobal(point)):
                self.pending = None
                return
            cover, _ = native.probe(owner, [point])
        except Exception:
            self.pending = self.last_count = None
            self.quiet_until = now + 60
            return
        if not cover:
            self.pending = None
            return
        key = (id(owner), cover)
        count = 1
        if self.pending and self.pending[0] == key and now - self.pending[1] <= 6:
            count += self.pending[2]
        self.pending = (key, now, count)
        if count >= 3:
            self.pending = None
            self.quiet_until = now + 90
            shortcut = owner.shortcut_actions['check_pointer'].shortcut().toString(QKeySequence.SequenceFormat.NativeText)
            message = t('pointer.cover', app=cover.name)
            caption = t('pointer.title') + ('  ' + shortcut if shortcut else '')
            button = QPushButton(caption, owner.statusbar)
            button.setObjectName('pointerNotice')
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setToolTip(message)
            button.clicked.connect(owner._check_pointer)
            owner.statusbar.addPermanentWidget(button)
            QTimer.singleShot(20000, button.deleteLater)
            owner.statusbar.showMessage(message, 20000)
