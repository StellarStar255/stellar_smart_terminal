"""Loopback-only Qt peer for Android emulator checks. Never writes to a real PTY."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import threading
from types import SimpleNamespace

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PyQt6.QtCore import QSettings, QTimer
from PyQt6.QtGui import QPainter, QPixmap
from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget
import pyte
from terminal_screen import CompatibleHistoryScreen
import mobile_terminal as mobile


def main(folder):
    app = QApplication([])
    assert not (folder / "phone.json").exists(), "Use an empty test directory"
    mobile.addresses = lambda: ["127.0.0.1"]
    from scripts.phone_test_vault import TestVault
    vault = TestVault()
    mobile.mobile_keys._backend = lambda: vault
    mobile.pairing_file = lambda: folder / "phone.json"
    mobile.safety_store = lambda: QSettings(str(folder / "settings.ini"), QSettings.Format.IniFormat)
    owner = QMainWindow()
    panes = []
    owner._owns_terminal = lambda item: item in panes

    def consume(index, data):
        with (folder / "events").open("a") as log:
            print(index, data.hex(), file=log)
        return True

    for index, name in enumerate(("Orchard", "Library")):
        pane = QWidget(owner)
        pane._working_dir = name
        pane._backend = SimpleNamespace()
        pane._cleaned_up = False
        pane.is_running = lambda: True
        pane.get_cwd = lambda: None
        pane.screen = CompatibleHistoryScreen(42, 24, history=300)
        pane._screen_lock = threading.Lock()
        pane._write_to_backend = lambda data, i=index: consume(i, data)
        panes.append(pane)
    if (folder / "history").exists():
        stream = pyte.Stream(panes[0].screen)
        for n in range(260):
            stream.feed(f"Orchard sample {n:03d} · 已完成\r\n")
        stream.feed("\r\n" * 24)
    pyte.Stream(panes[0].screen).feed("\x1b[32m●\x1b[0m Orchard · Ready\r\n\r\n› Ask Codex to do anything")
    pyte.Stream(panes[1].screen).feed("Library\r\n$ ")
    panes[1]._last_interaction_sig = "review"
    dialog = mobile.Pairing(owner, panes[0])
    dialog.computer_name = "Garden Studio"
    dialog.name = lambda key: ("Codex" if dialog.targets[key][1] is panes[0] else "Shell")
    dialog.targets[secrets.token_hex(12)] = (owner, panes[1], panes[1]._backend)
    def receive_image(socket, payload):
        data = bytes(payload)
        valid = (data[:24] == dialog.selected.encode() and data[24:26] == b"\xff\xd8"
                 and data[-2:] == b"\xff\xd9" and dialog.permits(socket, dialog.selected))
        if valid:
            (folder / "image-ok").touch()
        socket.sendTextMessage(json.dumps({"accepted": valid}))

    dialog.receive_image = receive_image
    if (folder / "handoff").exists():
        for pane in panes:
            pane._phone_input = mobile.InputTurn(pane._backend, None, True, protected_until=0)
        change = dialog.change_input_owner

        def record_claim(term, message):
            if (folder / "stale").exists():
                term._phone_input = mobile.InputTurn(term._backend, None, True, protected_until=0)
            accepted = change(term, message)
            with (folder / "claims").open("a") as log:
                print(panes.index(term), message["inputAction"], accepted, file=log)
            return accepted

        dialog.change_input_owner = record_claim
    dialog.show()
    dialog.listen()
    assert dialog.server.serverAddress().isLoopback()
    dialog.remember.setChecked(True)
    cert = dialog.server.sslConfiguration().localCertificate().toDer()
    port = dialog.server.serverPort()
    invite = dict(v=1, host="127.0.0.1", port=port,
                  pin=hashlib.sha256(bytes(cert)).hexdigest(), secret=dialog.secret)
    if (folder / "bad-pin").exists():
        invite["pin"] = "0" * 64
    qr = mobile.qr_image(json.dumps(invite, separators=(",", ":")))
    image = QPixmap(720, 720)
    image.fill()
    painter = QPainter(image)
    for x in (16, 424):
        painter.drawPixmap(x, 220, 280, 280, qr)
    painter.end()
    assert image.save(str(folder / "camera.png"))
    (folder / "port").write_text(str(port))

    def tick():
        if dialog.phone and not dialog.approved and not dialog.persistent and (folder / "approve").exists():
            dialog.approve()
            dialog.hide()
        if dialog.approved:
            dialog.control.setChecked((folder / "control").exists())
            dialog.scrollback.setChecked((folder / "history").exists())
            dialog.refresh()
        if (folder / "stop").exists():
            app.quit()

    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(150)
    QTimer.singleShot(1200000, app.quit)
    app.exec()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
