"""Per-window Explorer operations. No paths or session objects are persisted."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime

from PyQt6 import sip
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QMenu, QToolButton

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
        self.button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = QMenu(self.button)
        self.menu.aboutToShow.connect(self._populate)
        self.button.setMenu(self.menu)
        self.refresh()

    def refresh(self):
        self.button.setText("☷" + (f" {len(self.pending)}" if self.pending else ""))
        label = t('transfer.title') + " · " + t('toolbar.history')
        self.button.setToolTip(label)
        self.button.setAccessibleName(label)

    def record(self, label, status, details=""):
        self.history.appendleft((datetime.now().strftime("%H:%M:%S"), label, status, details))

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
            self.refresh()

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
            menu.addAction(self.active.label.replace('&', '&&'), self.panel._reopen_transfer_job)
        if self.pending:
            menu.addSection(t('transfer.state_pending'))
            for task in self.pending:
                submenu = menu.addMenu(task.label.replace('&', '&&'))
                submenu.addAction(t('transfer.cancel'), lambda checked=False, item=task: self.cancel(item))
        menu.addSection(t('toolbar.history'))
        for when, label, status, details in self.history:
            title = f"{when}  {label} · {status}"
            action = menu.addAction(title.replace('&', '&&'))
            action.triggered.connect(lambda checked=False, text=title, body=details:
                                     MessageBox.information(self.panel, t('toolbar.history'), text,
                                                            details=body))
        if not self.history:
            menu.addAction("—").setEnabled(False)
