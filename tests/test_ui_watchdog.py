import logging
import threading
import time

from ui_watchdog import UiWatchdog


def test_blocked_thread_sampled_once_without_locals(caplog):
    private_text = "orchid-pond-secret"
    probe = UiWatchdog.__new__(UiWatchdog)
    probe.sample = (time.monotonic() - 4, 2, 5, 1200)
    probe.thread_id = threading.get_ident()
    probe.stop = threading.Event()
    with caplog.at_level(logging.INFO, logger='ui_watchdog'):
        worker = threading.Thread(target=probe.monitor)
        worker.start()
        try:
            time.sleep(1.25)
        finally:
            probe.stop.set()
            worker.join()
    assert caplog.text.count("windows=2 panes=5") == 1
    assert "test_blocked_thread_sampled_once" in caplog.text
    assert private_text not in caplog.text
