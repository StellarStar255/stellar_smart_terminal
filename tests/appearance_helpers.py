"""Wait for deferred Qt appearance changes in multi-window UI tests."""
import time

from PyQt6.QtTest import QTest


def wait_for_appearance(window):
    deadline = time.monotonic() + 5
    while window in window._pending_appearance:
        assert time.monotonic() < deadline, "Window never applied its pending appearance"
        QTest.qWait(10)
