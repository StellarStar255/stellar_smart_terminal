"""The desktop must boot without reading the optional SSH relay manager."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("failure", ["denied", "missing"])
def test_desktop_without_relay_manager(tmp_path, failure):
    program = """
import sys
from PyQt6.QtWidgets import QApplication, QLabel

class Unavailable:
    attempts = 0

    def find_spec(self, fullname, path, target=None):
        if fullname == "mobile_relay":
            self.attempts += 1
            if sys.argv[1] == "denied":
                raise PermissionError(1, "Operation not permitted", "mobile_relay.py")
            raise ModuleNotFoundError(name=fullname)

guard = Unavailable()
sys.meta_path.insert(0, guard)
app = QApplication([])
from main_window import MainWindow
window = MainWindow()
import mobile_terminal as mobile
mobile.start_saved_shares(window)
assert window.phone_btn and guard.attempts == 0
folder = mobile.pairing_file().parent
folder.mkdir(exist_ok=True, parents=True)
pending = folder / "retire-test.json"
pending.write_text("{}")
mobile.start_saved_shares(window)
assert pending.exists() and guard.attempts > 0
dialog = mobile.Pairing(window, None)
assert isinstance(dialog.relay_page, QLabel) and dialog.relay_page.text()
dialog.maintain_routes()
assert not dialog.relay_hosts()
dialog.reject()
sys.meta_path.remove(guard)
dialog = mobile.Pairing(window, None)
assert dialog.relay_page.__class__.__name__ == "RelayPage"
dialog.reject()
window.close()
app.processEvents()
"""
    subprocess.run([sys.executable, "-c", program, failure],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=25,
                   env=dict(os.environ, STELLAR_DATA_DIR=str(tmp_path), QT_QPA_PLATFORM="offscreen"))
