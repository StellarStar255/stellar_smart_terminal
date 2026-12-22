"""Diagnose lost pointer input without recording clicks or forcing window focus."""
import os
import time
import weakref

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QPoint, Qt, QTimer
from PyQt6.QtGui import QCursor, QKeySequence
from PyQt6.QtWidgets import (QApplication, QDialog, QLabel, QMainWindow, QPushButton,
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


def _inspect(owner, preferred=None):
    points = _points(owner)
    if preferred is not None and owner.rect().contains(owner.mapFromGlobal(preferred)):
        points.insert(0, preferred)
    try:
        cover, point = native.probe(owner, points)
        return cover, point, 'pointer.cover' if cover else 'pointer.clear'
    except Exception:
        # Window managers may deny inspection or remove a window mid-query.
        return None, None, 'pointer.unavailable'


def _ignored():
    app = QApplication.instance()
    if not hasattr(app, '_ignored_pointer_apps'):
        app._ignored_pointer_apps = set()
    return app._ignored_pointer_apps


def _restore_focus(owner, target):
    if (sip.isdeleted(owner) or target is None or sip.isdeleted(target)
            or not owner.isVisible() or owner.isMinimized()
            or not target.isVisible() or not target.isEnabled() or target.window() is not owner
            or QApplication.applicationState() != Qt.ApplicationState.ApplicationActive
            or QApplication.activeWindow() not in (None, owner)
            or QApplication.activePopupWidget() or QApplication.activeModalWidget()):
        return
    # Never undo an explicit pane/tab change while the diagnostic was open.
    if target in owner.tab_terminals.get(owner.tab_widget.currentIndex(), []) and owner.terminal is not target:
        return
    if QApplication.focusWidget() not in (None, owner, target, owner.tab_widget):
        return
    # Cocoa may leave the application active with no key window on dialog close.
    if not owner.isActiveWindow():
        owner.activateWindow()
    target.setFocus(Qt.FocusReason.OtherFocusReason)


def show_check(owner, preferred=None):
    notice = owner.findChild(QPushButton, 'pointerNotice')
    preferred = getattr(notice, 'checked_point', preferred)
    if notice:
        notice.setObjectName('')
        if owner.statusbar.currentMessage() == notice.toolTip():
            owner.statusbar.clearMessage()
        notice.hide()
        notice.deleteLater()
    existing = owner.findChild(QDialog, 'pointerCheck')
    if existing and existing.isVisible():
        existing.raise_()
        existing.activateWindow()
        return
    # Delayed actions from a previous check must never affect a newer one.
    token = owner._pointer_check_token = object()

    def current():
        return (not sip.isdeleted(owner) and owner._pointer_check_token is token
                and owner.isVisible() and not owner.isMinimized())

    target = owner.focusWidget() or owner.terminal
    status = recover(owner)
    if status == 'pointer.prompt':
        owner.statusbar.showMessage(t(status), 8000)
        return
    cover, point, result = _inspect(owner, preferred)
    dialog = QDialog(owner, Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint)
    dialog.setObjectName('pointerCheck')

    def finished(_):
        dialog.setObjectName('')  # Deferred deletion may outlive a new check.
        QTimer.singleShot(60, lambda: current() and _restore_focus(owner, target))

    dialog.finished.connect(finished)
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
        QTimer.singleShot(100, reopen)

    def reopen():
        if (current() and QApplication.applicationState() == Qt.ApplicationState.ApplicationActive
                and QApplication.activeWindow() in (None, owner)
                and not QApplication.activeModalWidget() and not QApplication.activePopupWidget()):
            show_check(owner, point if point is not None else preferred)

    retry_button = QPushButton(t('notice.retry'))
    retry_button.clicked.connect(retry)
    layout.addWidget(retry_button)

    def hide():
        dialog.close()
        # Let the window manager remove the diagnostic surface before probing.
        QTimer.singleShot(180, apply_hide)

    def apply_hide():
        if not current():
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
        if not current():
            return
        try:
            ok = native.hidden(cover)
        except Exception:
            ok = False
        if not ok:
            owner.statusbar.showMessage(t('pointer.failed'), 8000)
            return
        other, hit, state = _inspect(owner, point)
        if other and (other.pid, other.name) not in _ignored():
            _notice(owner, other, hit)
        elif state == 'pointer.unavailable':
            owner.statusbar.showMessage(t(state), 8000)
        else:
            owner.statusbar.showMessage(t('pointer.sent'), 8000)

    if cover and cover.can_hide:
        key = 'pointer.hide' if QApplication.platformName() == 'cocoa' else 'pointer.minimize'
        button = QPushButton(t(key, app=cover.name.replace('&', '&&')))
        button.setAutoDefault(False)
        button.clicked.connect(hide)
        layout.addWidget(button)
    if cover:
        def ignore():
            _ignored().add((cover.pid, cover.name))
            for window in QApplication.topLevelWidgets():
                if not isinstance(window, QMainWindow):
                    continue
                alert = window.findChild(QPushButton, 'pointerNotice')
                if alert and getattr(alert, 'source', None) == (cover.pid, cover.name):
                    alert.hide()
                    alert.deleteLater()
                    if window.statusBar().currentMessage() == t('pointer.cover', app=cover.name):
                        window.statusBar().clearMessage()
            dialog.reject()

        mute = QPushButton(t('pointer.ignore'))
        mute.setAutoDefault(False)
        mute.clicked.connect(ignore)
        layout.addWidget(mute)
    dialog.resize(440, dialog.sizeHint().height())
    dialog.show()
    dialog.activateWindow()
    close.setFocus()


def _notice(owner, cover, point):
    old = owner.findChild(QPushButton, 'pointerNotice')
    if old:
        old.setObjectName('')
        old.hide()
        old.deleteLater()
    shortcut = owner.shortcut_actions['check_pointer'].shortcut().toString(QKeySequence.SequenceFormat.NativeText)
    message = t('pointer.cover', app=cover.name)
    caption = t('pointer.title') + ('  ' + shortcut if shortcut else '')
    button = QPushButton(caption, owner.statusbar)
    button.setObjectName('pointerNotice')
    button.checked_point = point
    button.source = (cover.pid, cover.name)
    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    button.setToolTip(message)
    button.clicked.connect(owner._check_pointer)
    owner.statusbar.addPermanentWidget(button)
    QTimer.singleShot(20000, button.deleteLater)
    owner.statusbar.showMessage(message, 20000)
    QTimer.singleShot(0, lambda: _position_notice(owner, button))


def _position_notice(owner, button):
    if sip.isdeleted(button) or not button.isVisible() or not owner.isActiveWindow():
        return
    # Prefer the status bar. If covered, try the other corners inside the
    # same window, never create an independent always-on-top overlay.
    def clear(rect):
        return not native.probe(owner, [owner.mapToGlobal(p) for p in (
            rect.center(), rect.topLeft(), rect.topRight(), rect.bottomLeft(), rect.bottomRight())])[0]
    try:
        rect = button.rect().translated(button.mapTo(owner, QPoint()))
        if clear(rect):
            return
        rect.setSize(button.sizeHint())
        for corner in (owner.rect().bottomLeft(), owner.rect().topLeft(), owner.rect().topRight()):
            rect.moveLeft(max(6, corner.x() - rect.width() - 6))
            rect.moveTop(max(6, corner.y() - rect.height() - 6))
            if owner.rect().contains(rect) and clear(rect):
                owner.statusbar.removeWidget(button)
                button.setParent(owner)
                button.setGeometry(rect)
                button.show()
                button.raise_()
                return
    except Exception:
        return  # Leave the keyboard-accessible fallback in the status bar.


class PointerMonitor(QObject):
    """A single process-wide observer. Only inspect windows after missed input."""
    def __init__(self, app, window_type):
        super().__init__(app)
        self.window_type = window_type
        self.last_owner = None
        self.resume_check = None
        self.last_count = None
        self.delivered = False
        self.pending = None
        self.quiet_until = 0
        self.idle_ticks = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        if app.platformName() in ('cocoa', 'windows') or (
                app.platformName() == 'xcb' and not os.environ.get('WAYLAND_DISPLAY')):
            app.installEventFilter(self)
            app.applicationStateChanged.connect(self.state_changed)
            self.state_changed(app.applicationState())

    def state_changed(self, state):
        if state == Qt.ApplicationState.ApplicationActive:
            self.timer.start(500)
            if self.resume_check:
                QTimer.singleShot(150, self._resume)
        elif self.timer.isActive():
            self.timer.stop()
            # Take one final foreground sample if a click transferred focus.
            # Never count clicks made while another app is active.
            owner = self.last_owner() if self.last_owner else None
            if (owner is not None and not sip.isdeleted(owner) and not self.delivered
                    and self.last_count is not None):
                try:
                    count = self._misses(native.press_count())
                    point = QCursor.pos()
                    now = time.monotonic()
                    if count and now >= self.quiet_until and owner.rect().contains(owner.mapFromGlobal(point)):
                        cover, _ = native.probe(owner, [point])
                        if cover:
                            self.resume_check = (self.last_owner, cover, point, now, count, self.pending)
                except Exception:
                    self.resume_check = None
        self.last_count = self.pending = self.last_owner = None
        self.delivered = False

    def _resume(self):
        if not self.resume_check or not self.timer.isActive():
            return
        (ref, expected, point, stamp, count, prior), self.resume_check = self.resume_check, None
        owner = ref()
        app = QApplication.instance()
        if (not owner or sip.isdeleted(owner) or app.activeWindow() is not owner
                or time.monotonic() - stamp > 30 or app.activeModalWidget() or app.activePopupWidget()
                or not owner.rect().contains(owner.mapFromGlobal(point))):
            return
        try:
            cover, _ = native.probe(owner, [point])
        except Exception:
            return
        if cover == expected:
            # A single click may intentionally select a floating app.
            self.pending = prior
            self._record(owner, point, cover, count, stamp)

    def _misses(self, sample):
        if self.last_count is None or self.delivered:
            return 0
        if isinstance(sample, bool):
            return int(sample and not self.last_count)
        delta = sample - self.last_count
        return min(delta, 3) if delta > 0 else 0

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            self.resume_check = None
            self.delivered = True
            self.pending = None
        return False

    def tick(self):
        app = QApplication.instance()
        owner = app.activeWindow()
        now = time.monotonic()
        if now < self.quiet_until:
            self.pending = self.last_count = None
            if self.timer.isActive():
                self.timer.start(max(500, int((self.quiet_until - now) * 1000)))
            return
        if self.timer.isActive() and self.timer.interval() > 1500:
            self.timer.start(500)
        if self.pending and now - self.pending[1][-1] > 6:
            self.pending = None
        if (not isinstance(owner, self.window_type) or not owner.isVisible() or owner.isMinimized()
                or app.activePopupWidget() or app.activeModalWidget() or QWidget.mouseGrabber()
                or getattr(app, '_active_layout_drag', None)):
            self.pending = self.last_count = None
            return
        try:
            sample = native.press_count()
            count = self._misses(sample)
            if self.last_owner and self.last_owner() is not owner:
                self.pending = None
                if not isinstance(sample, bool):
                    count = min(1, count)
            self.last_owner = weakref.ref(owner)
            self.idle_ticks = self.idle_ticks + 1 if sample == self.last_count else 0
            # Counters retain short clicks between polls. Button-state backends
            # only sample, so speed those up briefly after the first miss.
            if isinstance(sample, bool):
                interval = 150 if (count or self.pending) and self.idle_ticks < 30 else 500
            else:
                interval = 1500 if self.idle_ticks >= 10 else 500
            if self.timer.isActive() and self.timer.interval() != interval:
                self.timer.start(interval)
            self.last_count, self.delivered = sample, False
            if not count:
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
        self._record(owner, point, cover, count, now)

    def _record(self, owner, point, cover, count, now):
        if not cover or (cover.pid, cover.name) in _ignored():
            self.pending = None
            return
        key = (id(owner), cover)
        # Keep individual times so a slow trickle cannot extend the window.
        previous = self.pending[1] if self.pending and self.pending[0] == key else ()
        times = tuple(t for t in previous if now - t <= 6) + (now,) * count
        self.pending = (key, times)
        if len(times) >= 3:
            self.pending = None
            self.quiet_until = now + 90
            _notice(owner, cover, point)
