"""Per-window Explorer operations. No paths or session objects are persisted."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime

from PyQt6 import sip
from PyQt6.QtCore import QSize, Qt, QTimer
from PyQt6.QtWidgets import QMenu, QToolButton

from transfer_progress import BAR_SCALE
from i18n import t
from message_box import MessageBox, notify


@dataclass(eq=False)
class PendingOperation:
    label: str
    run: object


class ExplorerOperations:
    def __init__(self, panel):
        self.panel = panel
        self.history = deque(maxlen=100)
        self.pending = deque()
        self.active = None
        self.timer = QTimer(panel)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._advance)
        self.button = QToolButton(panel)
        self.button.setAutoRaise(True)
        self.button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.setIconSize(QSize(16, 16))
        self.button.setFixedHeight(23)
        self.button.setMinimumWidth(23)
        self.button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._compact = False
        self._icons = None
        self._display = None
        self.button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = QMenu(self.button)
        self.menu.aboutToShow.connect(self._populate)
        self.button.setMenu(self.menu)
        self.refresh()

    def watch(self, job):
        job.progress_changed.connect(self.refresh)
        job.visibility_changed.connect(self.refresh)
        self.refresh()

    def set_compact(self, compact):
        if compact != self._compact:
            self._compact = compact
            self._display = None
            self.refresh()

    def set_icons(self, history, queue):
        self._icons = (history, queue)
        self._display = None
        self.refresh()

    def refresh(self):
        if sip.isdeleted(self.button):
            return
        job = self.panel._active_transfer_job()
        collapsed = job is not None and not self.panel._transfer_chip.isHidden()
        running = self.active is not None and not collapsed
        pending = len(self.pending)
        percent = f"{job.overall_value() * 100 // BAR_SCALE}%" if job is not None else ""
        label = t('transfer.title')
        if running:
            label += " · " + t('transfer.state_running') + (" " + percent if percent else "")
        if pending:
            label += f" · {t('transfer.state_pending')} {pending}"
        if self.history:
            label += " · " + t('toolbar.history')
        state = running, pending, percent, collapsed, label, t('transfer.reopen')
        if state == self._display:
            return
        self._display = state
        # A collapsed dialog has its own one-click restore button in the search row.
        self.panel._transfer_chip.setText(t('transfer.reopen') + (" " + percent if collapsed else ""))
        count = int(running) + pending
        if self._icons:
            self.button.setIcon(self._icons[bool(count)])
        caption = str(count) if count else ""
        if running and percent:
            caption = f"{percent} · {count}"
        if count and self._compact:
            # A transfer must not force a narrow sidebar wider. Keep the exact
            # progress and task count accessible in the tooltip and menu.
            label += f" · {count}"
            caption = ""
        self.button.setText(caption)
        # Reserve a stable width across percentage updates to avoid path reflows.
        sample = f"100% · {count}" if caption and running and percent else caption
        self.button.setFixedWidth(30 + self.button.fontMetrics().horizontalAdvance(sample) if sample else 23)
        self.button.setToolTip(label)
        self.button.setAccessibleName(label)
        self.button.setVisible(bool(count or self.history))

    def record(self, label, status, details=""):
        self.history.appendleft((datetime.now().strftime("%H:%M:%S"), label, status, details))
        self.refresh()

    def submit(self, label, run):
        task = PendingOperation(label, run)
        if self.active or self.pending or self.panel._active_transfer_job() is not None:
            self.pending.append(task)
            self.refresh()
            if not self.active:
                self.timer.start(100)
            if self.panel.isVisible():
                notify(self.panel, f"{t('transfer.state_pending')} · {label}")
            return True
        return self._execute(task)

    def _execute(self, task):
        self.active = task
        self.refresh()
        try:
            return task.run()
        finally:
            self.active = None
            if not sip.isdeleted(self.panel):
                self.refresh()
                if self.pending:
                    self.timer.start(0)

    def _advance(self):
        if self.active or not self.pending:
            return
        if self.panel._active_transfer_job() is not None:
            self.timer.start(100)
            return
        task = self.pending.popleft()
        try:
            self._execute(task)
        except Exception as exc:
            self.record(task.label, t('explorer.error'), str(exc))
            if not sip.isdeleted(self.panel):
                MessageBox.warning(self.panel, t('explorer.error'), str(exc))

    def cancel(self, task):
        if task in self.pending:
            self.pending.remove(task)
            self.record(task.label, t('transfer.state_skipped'))

    def shutdown(self):
        self.timer.stop()
        for task in list(self.pending):
            self.cancel(task)

    def _populate(self):
        menu = self.menu
        menu.clear()
        menu.setStyleSheet(self.panel._menu_qss())
        if self.active:
            menu.addSection(t('transfer.state_running'))
            action = menu.addAction(self.active.label.replace('&', '&&'), self.panel._reopen_transfer_job)
            action.setEnabled(self.panel._active_transfer_job() is not None)
        if self.pending:
            menu.addSection(t('transfer.state_pending'))
            for task in self.pending:
                submenu = menu.addMenu(task.label.replace('&', '&&'))
                submenu.addAction(t('transfer.cancel'), lambda checked=False, item=task: self.cancel(item))
        if self.history:
            menu.addSection(t('toolbar.history'))
        for when, label, status, details in self.history:
            title = f"{when}  {label} · {status}"
            action = menu.addAction(title.replace('&', '&&'))
            action.triggered.connect(lambda checked=False, text=title, body=details:
                                     MessageBox.information(self.panel, t('toolbar.history'), text,
                                                            details=body))
