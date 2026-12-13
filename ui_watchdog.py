"""Sample a delayed Qt event loop without reading terminal content."""
import logging
import os
import re
import uuid
import sys
import threading
import time

from PyQt6.QtCore import QTimer

log = logging.getLogger(__name__)


def stack_locations(frame):
    locations = []
    while frame is not None and len(locations) < 32:
        code = frame.f_code
        locations.append(f"{os.path.basename(code.co_filename)}:{frame.f_lineno}:{code.co_name}")
        frame = frame.f_back
    return " <- ".join(locations)


class UiWatchdog:
    def __init__(self, app, window_type):
        self.app = app
        self.window_type = window_type
        self.thread_id = threading.get_ident()
        self.stop = threading.Event()
        self.timer = QTimer(app)
        self.timer.timeout.connect(self.beat)
        self.beat()
        self.timer.start(500)
        app.aboutToQuit.connect(self.stop.set)
        app.aboutToQuit.connect(self.timer.stop)
        threading.Thread(target=self.monitor, name="ui-watchdog", daemon=True).start()

    def beat(self):
        # Only the GUI thread touches Qt objects.
        windows = [w for w in self.app.topLevelWidgets() if isinstance(w, self.window_type)]
        panes = [term for w in windows for group in getattr(w, 'tab_terminals', {}).values()
                 for term in group]
        self.sample = (time.monotonic(), len(windows), len(panes),
                       sum(getattr(term, 'output_bytes', 0) for term in panes))

    def monitor(self):
        previous = self.sample
        reported = None
        event_id = None
        rate = 0
        while not self.stop.wait(0.5):
            sample = self.sample
            if sample != previous:
                elapsed = sample[0] - previous[0]
                if reported == previous:
                    log.info("UI heartbeat resumed id=%s gap=%.2fs", event_id, elapsed)
                    reported = None
                rate = max(0, sample[3] - previous[3]) / elapsed if elapsed > 0 else 0
                previous = sample
                continue
            delay = time.monotonic() - sample[0]
            if delay < 3 or sample == reported:
                continue
            reported = sample
            locations = stack_locations(sys._current_frames().get(self.thread_id))
            event_id = uuid.uuid4().hex
            log.info("UI heartbeat gap %.2fs windows=%d panes=%d prior_output_Bps=%.0f id=%s stack=%s",
                     delay, sample[1], sample[2], rate, event_id, locations)


_PREFIX = r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d{3} INFO ui_watchdog: UI heartbeat '
_GAP = re.compile(_PREFIX + r'gap (\d+\.\d+)s windows=(\d+) panes=(\d+) prior_output_Bps=(\d+) '
                  r'(?:id=([a-f0-9]{32}) )?stack=(.*)$')
_RESUME = re.compile(_PREFIX + r'resumed id=([a-f0-9]{32}) gap=(\d+\.\d+)s$')


def read_events(path):
    """Read diagnostic records only, across the existing four rotating files."""
    from collections import deque
    records = deque(maxlen=100)
    durations = {}
    for suffix in ('.3', '.2', '.1', ''):
        try:
            with open(str(path) + suffix, encoding='utf-8', errors='replace') as stream:
                for line in stream:
                    if ' INFO ui_watchdog: UI heartbeat ' not in line:
                        continue
                    match = _GAP.match(line)
                    if match:
                        records.append(match.groups())
                    elif match := _RESUME.match(line):
                        durations[match[2]] = match[3]
        except FileNotFoundError:
            continue
    return [(stamp, durations.get(key, '≥ ' + delay) + ' s', windows, panes, rate, stack)
            for stamp, delay, windows, panes, rate, key, stack in reversed(records)]


def show_diagnostics(owner):
    from PyQt6.QtCore import Qt, QObject, pyqtSignal
    from PyQt6.QtWidgets import (QDialog, QLabel, QPlainTextEdit, QPushButton, QTreeWidget,
                                 QTreeWidgetItem, QVBoxLayout)
    from app_logging import LOG_FILE
    from i18n import t

    class Reader(QObject):
        ready = pyqtSignal(object)

        def read(self):
            try:
                rows = read_events(LOG_FILE)
            except OSError:
                rows = None
            try:
                self.ready.emit(rows)
            except RuntimeError:
                pass  # Closed while reading.

    dialog = QDialog(owner)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.setWindowTitle(t('watch.title'))
    dialog.resize(780, 470)
    layout = QVBoxLayout(dialog)
    table = QTreeWidget()
    table.setRootIsDecorated(False)
    table.setHeaderLabels([t('watch.time'), t('watch.gap'), t('watch.windows'), t('watch.panes'),
                           t('watch.output') + ' (B/s)'])
    stack = QPlainTextEdit()
    stack.setReadOnly(True)
    refresh = QPushButton(t('window.refresh'))
    status = QLabel()
    layout.addWidget(table, 2)
    layout.addWidget(stack, 1)
    layout.addWidget(status)
    layout.addWidget(refresh)
    reader = Reader(dialog)

    def display(rows):
        refresh.setEnabled(True)
        table.clear()
        stack.clear()
        if rows is None:
            status.setText(t('watch.error'))
            return
        status.setText(t('watch.hint') if rows else t('watch.empty'))
        for row in rows:
            item = QTreeWidgetItem(table, list(row[:5]))
            item.setData(0, Qt.ItemDataRole.UserRole, row[-1].replace(' <- ', '\n'))
        for col in range(4):
            table.resizeColumnToContents(col)
        if rows:
            table.setCurrentItem(table.topLevelItem(0))

    def reload_records():
        status.setText('…')
        refresh.setEnabled(False)
        threading.Thread(target=reader.read, daemon=True, name='diagnostic-reader').start()

    table.currentItemChanged.connect(
        lambda item: stack.setPlainText(item.data(0, Qt.ItemDataRole.UserRole)) if item else None)
    reader.ready.connect(display, Qt.ConnectionType.QueuedConnection)
    refresh.clicked.connect(reload_records)
    dialog.show()
    reload_records()
