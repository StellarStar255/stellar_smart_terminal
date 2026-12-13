"""Sample a delayed Qt event loop without reading terminal content."""
import logging
import os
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
        rate = 0
        while not self.stop.wait(0.5):
            sample = self.sample
            if sample != previous:
                elapsed = sample[0] - previous[0]
                rate = max(0, sample[3] - previous[3]) / elapsed if elapsed > 0 else 0
                previous = sample
                continue
            delay = time.monotonic() - sample[0]
            if delay < 3 or sample == reported:
                continue
            reported = sample
            locations = stack_locations(sys._current_frames().get(self.thread_id))
            log.info("UI heartbeat gap %.2fs windows=%d panes=%d prior_output_Bps=%.0f stack=%s",
                     delay, sample[1], sample[2], rate, locations)
