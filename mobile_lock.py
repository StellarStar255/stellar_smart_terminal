"""Desktop session lock sampling for opt-in phone sharing policies."""
import os
import sys

from PyQt6.QtCore import QObject, QProcess, QTimer, pyqtSignal


def native_locked():
    if sys.platform == "darwin":
        import Quartz
        session = Quartz.CGSessionCopyCurrentDictionary()
        if not session:
            return None
        return bool(session.get("CGSSessionScreenIsLocked") or not session.get("kCGSSessionOnConsoleKey", True))
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.OpenInputDesktop.restype = wintypes.HANDLE
        desktop = user.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS
        if not desktop:
            return True if ctypes.get_last_error() == 5 else None
        handle = wintypes.HANDLE(desktop)
        try:
            name = ctypes.create_unicode_buffer(256)
            size = wintypes.DWORD()
            if user.GetUserObjectInformationW(handle, 2, name, ctypes.sizeof(name), ctypes.byref(size)):
                return name.value.lower() != "default"
        finally:
            user.CloseDesktop(handle)
    return None


class LockMonitor(QObject):
    changed = pyqtSignal()
    ready = pyqtSignal()

    def __init__(self, parent, needed=lambda: True):
        super().__init__(parent)
        self.needed = needed
        self.generation = 0
        self.mode = "keep"
        self.locked = False
        self.pending = False
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.tick)
        self.process = None

    def configure(self, mode):
        if mode == self.mode:
            return
        self.mode = mode
        self.timer.stop()
        if self.process:
            process, self.process = self.process, None
            process.kill()
        if mode == "keep" or not self.needed():
            self.update(False)
            return
        self.begin()

    def tick(self):
        if self.pending or self.process or self.needed():
            self.poll()
        else:
            self.timer.stop()
            self.update(False)

    def begin(self):
        # A new listener must sample again, even if the last one ended unlocked.
        if self.mode == "keep" or self.timer.isActive():
            return
        self.locked = None
        self.pending = True
        self.timer.start()
        self.poll()
        if self.pending:
            self.changed.emit()

    def update(self, locked):
        initial, self.pending = self.pending, False
        if initial or self.locked != locked:
            self.locked = locked
            self.changed.emit()
        if initial:
            self.ready.emit()

    def poll(self):
        if self.mode == "keep" or self.process:
            return
        if sys.platform.startswith("linux"):
            process = self.process = QProcess(self)

            def finish(*_):
                if self.process is process:
                    self.process = None
                    hint = bytes(process.readAllStandardOutput()).strip()
                    self.update({b"yes": True, b"no": False}.get(hint) if process.exitCode() == 0 else None)
                process.deleteLater()

            process.finished.connect(finish)
            process.errorOccurred.connect(finish)
            timeout = QTimer(process, interval=1500, singleShot=True)
            timeout.timeout.connect(process.kill)
            timeout.start()
            process.start("loginctl", ["show-session", os.environ.get("XDG_SESSION_ID") or "auto",
                                       "--property=LockedHint", "--value"])
            return
        try:
            locked = native_locked()
        except Exception:
            locked = None
        self.update(locked)
